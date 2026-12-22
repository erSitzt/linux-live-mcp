#!/bin/bash
# Erzeugt aus dem ISO ein "USB-Stick"-Disk-Image mit fertiger Datenpartition (LMCPDATA),
# z.B. für Hyper-V (VHDX), VirtualBox (VDI) oder QEMU (raw).
#   ./make-disk-image.sh out/livemcp-amd64.iso out/stick.vhdx [Größe=4G] [Token]
# Ohne Token erzeugt das Live-System beim ersten Start eins. Läuft in Docker (privilegiert).
set -euo pipefail
cd "$(dirname "$0")"
ISO=${1:?ISO}; OUT=${2:?Ziel (.vhdx|.vdi|.img)}; SIZE=${3:-4G}; TOKEN=${4:-}
DOCKER=${DOCKER:-docker}
FMT=raw; case $OUT in *.vhdx) FMT=vhdx;; *.vdi) FMT=vdi;; *.qcow2) FMT=qcow2;; esac
mkdir -p "$(dirname "$OUT")"
"$DOCKER" run --rm --privileged -v "$PWD:/w" -e ISO="$ISO" -e OUT="$OUT" -e SIZE="$SIZE" -e TOKEN="$TOKEN" -e FMT="$FMT" -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  debian:trixie bash -euc '
    apt-get update -qq && apt-get install -y -qq qemu-utils e2fsprogs fdisk >/dev/null 2>&1
    cd /w; RAW=$(mktemp /tmp/stick.XXXX.img)
    truncate -s "$SIZE" "$RAW"; dd if="$ISO" of="$RAW" conv=notrunc bs=4M status=none
    read -r start _ <<<"$(sfdisk -F "$RAW" | awk "\$1 ~ /^[0-9]+\$/ {l=\$0} END{print l}")"
    start=$(( (start + 2047) / 2048 * 2048 ))
    echo "start=$start, type=L" | sfdisk --append -q "$RAW"
    L=$(losetup -f --show -o $((start*512)) "$RAW")
    mkfs.ext4 -q -F -L LMCPDATA "$L"
    if [ -n "$TOKEN" ]; then
      mkdir -p /mnt/d; mount "$L" /mnt/d; mkdir -p /mnt/d/livemcp
      echo "$TOKEN" > /mnt/d/livemcp/token; chmod 700 /mnt/d/livemcp; chmod 600 /mnt/d/livemcp/token
      umount /mnt/d
    fi
    losetup -d "$L"
    if [ "$FMT" = raw ]; then mv "$RAW" "$OUT"; else qemu-img convert -O "$FMT" "$RAW" "$OUT"; rm -f "$RAW"; fi
    chown "$HOST_UID:$HOST_GID" "$OUT"; chmod 644 "$OUT"
    sfdisk -l "$OUT" 2>/dev/null | tail -4 || true; ls -la "$OUT"'
