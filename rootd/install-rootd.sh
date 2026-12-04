#!/usr/bin/env bash
# Install or remove agent-sudo-rootd, the root service behind agent-sudo's
# `telegram` backend. Run as root (sudo ./install.sh --rootd). Installs
# root-owned COPIES, never links: root must not run files a user can edit.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)

usage() {
  cat <<'EOF'
usage: sudo ./install.sh --rootd [--no-setup]
       sudo ./install.sh --uninstall-rootd [--purge]

--rootd            copy the daemon to /usr/local/libexec, the units to
                   /etc/systemd/system, run `agent-sudo-rootd setup` if there
                   is no config yet, then enable the socket. Re-run to upgrade.
--no-setup         don't run setup (run it later, then enable the socket).
--uninstall-rootd  stop and remove the units and the daemon.
--purge            with --uninstall-rootd: also delete the config (bot token,
                   TOTP secret) and the state. The log is kept.
--root DIR         install into a staging directory (tests): no root needed,
                   no systemctl, no setup.
EOF
}

mode='' setup=1 purge=0 root=''
while [ $# -gt 0 ]; do
  case $1 in
    --rootd) mode=install; shift ;;
    --uninstall-rootd) mode=uninstall; shift ;;
    --no-setup) setup=0; shift ;;
    --purge) purge=1; shift ;;
    --root) [ $# -ge 2 ] || { usage >&2; exit 64; }; root=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 64 ;;
  esac
done
[ -n "$mode" ] || { usage >&2; exit 64; }
if [ -n "$root" ]; then
  [[ $root = /* ]] || { echo '--root must be an absolute path' >&2; exit 64; }
  setup=0
elif [ "$EUID" -ne 0 ]; then
  flag=--rootd; [ "$mode" = install ] || flag=--uninstall-rootd
  echo "agent-sudo-rootd is a root service: run this with sudo (sudo ./install.sh $flag)" >&2
  exit 1
fi

libexec=$root/usr/local/libexec
units=$root/etc/systemd/system
confdir=$root/etc/agent-sudo-rootd
statedir=$root/var/lib/agent-sudo-rootd
daemon=$libexec/agent-sudo-rootd
logrotate=$root/etc/logrotate.d/agent-sudo-rootd
sysctl() { [ -n "$root" ] || systemctl "$@"; }

# Root will run the daemon from $daemon and read units and config from these
# places: no other user may be able to replace any directory on the way.
# Checks each path as written (links must be root's) and as resolved.
check_chain() {
  local p owner mode
  for p in "$1" "$(realpath -m "$1")"; do
    while :; do
      if [ -e "$p" ] || [ -L "$p" ]; then
        read -r owner mode < <(stat -c '%u %a' "$p")
        if [ "$owner" != 0 ] || { [ ! -L "$p" ] && (( 8#$mode & 8#022 )); }; then
          echo "agent-sudo-rootd: $p must be owned by root and not writable by group or others; not installing" >&2
          return 1
        fi
      fi
      [ "$p" != / ] || break
      p=$(dirname "$p")
    done
  done
}

if [ "$mode" = uninstall ]; then
  sysctl disable --now agent-sudo-rootd.socket 2>/dev/null || true
  sysctl stop agent-sudo-rootd.service 2>/dev/null || true
  rm -f "$units/agent-sudo-rootd.socket" "$units/agent-sudo-rootd.service" "$daemon" "$logrotate"
  sysctl daemon-reload
  echo "Removed the agent-sudo-rootd units and $daemon."
  if [ "$purge" = 1 ]; then
    rm -rf "$confdir" "$statedir"
    echo "Deleted $confdir (bot token, TOTP secret) and $statedir."
  else
    echo "Kept $confdir (bot token, TOTP secret); --purge deletes it."
  fi
  echo "Kept the log, $root/var/log/agent-sudo-rootd.log."
  exit 0
fi

if [ -z "$root" ] && [ ! -x /usr/bin/python3 ]; then
  echo 'agent-sudo-rootd needs /usr/bin/python3 (3.9 or later).' >&2
  exit 1
fi
if [ -z "$root" ]; then
  for d in "$libexec" "$units" "$confdir" "$(dirname "$logrotate")"; do check_chain "$d" || exit 1; done
fi
umask 022
install -d -m 0755 "$libexec" "$units"
install -m 0755 "$here/agent-sudo-rootd" "$daemon"
install -m 0644 "$here/agent-sudo-rootd.socket" "$here/agent-sudo-rootd.service" "$units/"
if [ -d "$(dirname "$logrotate")" ] || [ -n "$root" ]; then
  install -D -m 0644 "$here/agent-sudo-rootd.logrotate" "$logrotate"
fi
echo "Installed $daemon (sha256 $(sha256sum "$daemon" | cut -c1-16)) and the units in $units."
sysctl daemon-reload

if [ ! -e "$confdir/config" ] && [ "$setup" = 1 ]; then
  /usr/bin/python3 -I "$daemon" setup || {
    echo "Setup did not finish. Run it again: sudo $daemon setup" >&2
    exit 1
  }
fi
if [ -e "$confdir/config" ] && [ -z "$root" ]; then
  /usr/bin/python3 -I "$daemon" check
  systemctl enable --now agent-sudo-rootd.socket
  systemctl try-restart agent-sudo-rootd.service   # an upgrade takes effect now
  echo 'Ready. Agents use it with AGENT_SUDO_BACKEND=telegram, or backend = telegram in ~/.config/agent-sudo/config.'
else
  echo "Next: sudo $daemon setup, then sudo systemctl enable --now agent-sudo-rootd.socket"
fi
