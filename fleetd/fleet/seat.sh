#!/bin/sh
# Makes a Linux user a Fleet seat on this machine: the hub's fleetd (running as HUBUSER) can then
# reach that user over ssh on 127.0.0.1:2222 and run their agents, terminal and files as them.
# `fleet seat add USER` prints the line to run this with; run it with sudo:
#
#   sudo sh seat.sh USER HUBUSER
#
# What it changes (all of it local to this machine):
#   - /etc/ssh/sshd_config.d/20-fleet-seats.conf: sshd on 127.0.0.1:2222 only, keys only, seat users only
#   - ssh.socket enabled, so sshd starts when something connects
#   - the hub's seat key in USER's ~/.ssh/authorized_keys, usable from 127.0.0.1 only
#   - loginctl enable-linger USER, so their agents keep running after they log out and start at boot
set -eu

die() { printf 'fleet seat: %s\n' "$*" >&2; exit 1; }
say() { printf 'fleet seat: %s\n' "$*"; }

[ "$(id -u)" = 0 ] || die "run this with sudo"
[ $# -eq 2 ] || die "usage: sudo sh seat.sh USER HUBUSER"
SEAT=$1 HUB=$2
case $SEAT in *[!a-z0-9_-]*|"") die "bad user name: $SEAT" ;; esac
case $HUB in *[!a-z0-9_-]*|"") die "bad hub user name: $HUB" ;; esac
[ "$SEAT" != "$HUB" ] || die "the seat user has to be someone other than the hub user"
[ "$SEAT" != root ] || die "root can't be a seat"
getent passwd "$SEAT" >/dev/null || die "there's no user $SEAT; create it first (sudo adduser $SEAT)"
HUB_HOME=$(getent passwd "$HUB" | cut -d: -f6) || die "there's no user $HUB"
SEAT_HOME=$(getent passwd "$SEAT" | cut -d: -f6)
KEY=$HUB_HOME/.ssh/fleet_seat.pub
[ -r "$KEY" ] || die "$KEY is missing; run \`fleet seat add $SEAT\` as $HUB first"
command -v sshd >/dev/null || [ -x /usr/sbin/sshd ] || die "openssh-server isn't installed (sudo apt install openssh-server)"

# sshd for seats: loopback only, so nothing new is reachable from the network.
CONF=/etc/ssh/sshd_config.d/20-fleet-seats.conf
OLD_USERS=""
[ -f "$CONF" ] && OLD_USERS=$(sed -n 's/^AllowUsers //p' "$CONF")
USERS=$(printf '%s\n' $OLD_USERS "$SEAT" | sort -u | tr '\n' ' ' | sed 's/ $//')
TMP=$(mktemp)
cat > "$TMP" <<EOF
# Fleet seats (fleetd/fleet/seat.sh): the hub's fleetd, running as $HUB, reaches each seat user here.
# Loopback only; keys only; only these users may log in through it.
Port 2222
ListenAddress 127.0.0.1
AllowUsers $USERS
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
UsePAM yes
AllowStreamLocalForwarding yes
EOF
install -m 644 "$TMP" "$CONF"
rm -f "$TMP"
/usr/sbin/sshd -t || { die "sshd rejected the configuration; see above ($CONF)"; }
say "sshd for seats: 127.0.0.1:2222, users: $USERS"
systemctl daemon-reload  # Ubuntu's socket generator reads Port and ListenAddress from sshd_config
systemctl enable --now ssh.socket >/dev/null 2>&1 || systemctl enable --now ssh.service
systemctl restart ssh.socket 2>/dev/null || systemctl restart ssh.service

# The hub's key, accepted only from this machine.
install -d -o "$SEAT" -g "$(id -gn "$SEAT")" -m 700 "$SEAT_HOME/.ssh"
AUTH=$SEAT_HOME/.ssh/authorized_keys
KEYDATA=$(cut -d' ' -f1,2 "$KEY")
if ! grep -qF "$KEYDATA" "$AUTH" 2>/dev/null; then
  printf 'from="127.0.0.1",no-agent-forwarding,no-X11-forwarding %s fleet-seat-%s\n' "$KEYDATA" "$HUB" >> "$AUTH"
fi
chown "$SEAT:$(id -gn "$SEAT")" "$AUTH"
chmod 600 "$AUTH"
say "the hub's key can log in as $SEAT from 127.0.0.1"

loginctl enable-linger "$SEAT"
say "linger on for $SEAT: their agents keep running and start at boot"
say "done; now run \`fleet seat add $SEAT\` again as $HUB to finish"
