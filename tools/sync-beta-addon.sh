#!/usr/bin/env bash
# Regenerate addon-beta/ (the "(Beta)" add-on) from addon/ for the given beta version.
#
#   tools/sync-beta-addon.sh 1.2.0-beta.1
#
# The beta is metadata only: it shares the image repositories, Dockerfile and run.sh of the stable
# add-on and differs in version, name, slug, stage and boot mode. DOCS.md and CHANGELOG.md are written
# by hand and never touched here.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="${1:-}"
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+-beta\.[1-9][0-9]*$ ]]; then
  echo "usage: tools/sync-beta-addon.sh <x.y.z-beta.N>" >&2
  exit 2
fi

SRC="$ROOT/addon"
OUT="$ROOT/addon-beta"
mkdir -p "$OUT"

# `boot: manual`: both add-ons use the same transceiver and MQTT topics, so an installed beta must not
# start next to the stable add-on after a reboot unless the user asks for it.
{
  echo "# GENERATED from addon/config.yaml by tools/sync-beta-addon.sh — edit that file instead."
  sed -E \
    -e "s|^name: .*|name: \"EnOcean MQTT for Home Assistant (Beta)\"|" \
    -e "s|^description: .*|description: \"Beta test version - stop the stable add-on before starting this one\"|" \
    -e "s|^slug: .*|slug: \"enocean_mqtt_ha_beta\"|" \
    -e "s|^version: .*|version: \"$VERSION\"\\
stage: experimental\\
boot: manual|" \
    "$SRC/config.yaml"
} > "$OUT/config.yaml"

# The AppArmor profile name must equal the add-on slug.
sed 's/enocean_mqtt_ha/enocean_mqtt_ha_beta/g' "$SRC/apparmor.txt" > "$OUT/apparmor.txt"

rm -rf "$OUT/translations"
cp -R "$SRC/translations" "$OUT/translations"
cp "$SRC/icon.png" "$SRC/logo.png" "$OUT/"

echo "addon-beta/ is now $VERSION — add a '## $VERSION' section to addon-beta/CHANGELOG.md"
