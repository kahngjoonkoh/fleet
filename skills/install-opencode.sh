#!/bin/sh
# Installs Fleet's /fleet-pull command for opencode. Rerun to update; it replaces earlier copies of
# Fleet's commands and nothing else.
#
#   curl -fsSL https://raw.githubusercontent.com/kahngjoonkoh/fleet/main/skills/install-opencode.sh | sh
set -eu

BASE=${FLEET_RAW:-https://raw.githubusercontent.com/kahngjoonkoh/fleet/main}/skills/opencode
DIR=${XDG_CONFIG_HOME:-$HOME/.config}/opencode/command

command -v curl >/dev/null || { echo "fleet: needs curl" >&2; exit 1; }
mkdir -p "$DIR"
for name in fleet-pull; do
  tmp=$(mktemp "$DIR/.$name.XXXXXX")
  if ! curl -fsSL "$BASE/$name.md" -o "$tmp"; then
    rm -f "$tmp"
    echo "fleet: couldn't download $name" >&2
    exit 1
  fi
  chmod 644 "$tmp"
  mv "$tmp" "$DIR/$name.md"
done
echo "fleet: installed /fleet-pull in $DIR. Restart opencode sessions that are already open."
