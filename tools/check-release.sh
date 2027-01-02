#!/usr/bin/env bash
# Guard for release.yml: decide which add-on a release tag belongs to and verify it is consistent.
#
#   tools/check-release.sh <tag> <true|false: GitHub "pre-release" flag>
#
# Prints `version=` and `latest=` lines for $GITHUB_OUTPUT. v<x.y.z>-beta.<N> must match
# addon-beta/config.yaml and be a pre-release; any other tag must match addon/config.yaml and must not
# be one. Only stable releases may move the image tag `latest`.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="${1:?tag missing}"
PRERELEASE="${2:?pre-release flag missing}"
WANTED="${TAG#v}"

if [[ "$WANTED" == *-beta.* ]]; then
  CONFIG="addon-beta/config.yaml" EXPECTED="true" LATEST="false"
else
  CONFIG="addon/config.yaml" EXPECTED="false" LATEST="true"
fi

VERSION="$(sed -nE 's/^version:[[:space:]]*"?([^"]+)"?.*/\1/p' "$ROOT/$CONFIG")"
if [ "$VERSION" != "$WANTED" ]; then
  echo "::error::release tag $TAG does not match $CONFIG version $VERSION" >&2
  exit 1
fi
if [ "$PRERELEASE" != "$EXPECTED" ]; then
  echo "::error::release $TAG must have pre-release=$EXPECTED, but it is $PRERELEASE" >&2
  exit 1
fi

echo "version=$VERSION"
echo "latest=$LATEST"
