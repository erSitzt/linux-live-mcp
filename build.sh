#!/bin/bash
# Baut das LiveMCP-ISO in einem privilegierten Docker-Container.
#   ./build.sh            -> out/livemcp-amd64.iso
# DOCKER=docker.exe ./build.sh   (z.B. WSL ohne Docker-Desktop-Integration)
set -euo pipefail
cd "$(dirname "$0")"
DOCKER=${DOCKER:-docker}
IMG=livemcp-builder
NAME=livemcp-build-$$
mkdir -p out
"$DOCKER" build -t "$IMG" -f builder/Dockerfile .
"$DOCKER" volume create livemcp-apt-cache >/dev/null
trap '"$DOCKER" rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
# /build/cache als Volume: Paket-Cache bleibt zwischen Builds erhalten
"$DOCKER" run --privileged --name "$NAME" -v livemcp-apt-cache:/build/cache \
    -e MIRROR="${MIRROR:-http://deb.debian.org/debian/}" "$IMG" \
    bash -c 'mkdir -p /out && /livemcp/lb-build.sh'
"$DOCKER" cp "$NAME:/out/livemcp-amd64.iso" out/livemcp-amd64.iso
"$DOCKER" cp "$NAME:/out/build.log" out/build.log
ls -lh out/livemcp-amd64.iso
