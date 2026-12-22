#!/bin/bash
# Startet das ISO als "USB-Stick" in QEMU mit UEFI (OVMF) und persistentem NVRAM,
# damit BootOrder/BootNext und Neustarts getestet werden können.
#   ./test-qemu.sh out/livemcp-amd64.iso        (benötigt qemu-system-x86 und ovmf)
# MCP danach unter http://localhost:8765/mcp, Bildschirm per VNC auf :5901 (localhost:5901).
set -euo pipefail
ISO=${1:-out/livemcp-amd64.iso}
W=${WORK:-out/qemu}; mkdir -p "$W"
first() { for f in "$@"; do [[ -f $f ]] && { echo "$f"; return; }; done; echo "OVMF fehlt (Paket ovmf)" >&2; exit 1; }
CODE=$(first /usr/share/OVMF/OVMF_CODE_4M.fd /usr/share/OVMF/OVMF_CODE.fd /usr/share/edk2/ovmf/OVMF_CODE.fd)
VARS=$(first /usr/share/OVMF/OVMF_VARS_4M.fd /usr/share/OVMF/OVMF_VARS.fd /usr/share/edk2/ovmf/OVMF_VARS.fd)
[[ -f $W/vars.fd ]] || cp "$VARS" "$W/vars.fd"
if [[ ! -f $W/stick.img ]]; then
    truncate -s 4G "$W/stick.img"
    dd if="$ISO" of="$W/stick.img" conv=notrunc bs=4M status=none
fi
[[ -f $W/internal.img ]] || truncate -s 8G "$W/internal.img"
KVM=(); [[ -w /dev/kvm ]] && KVM=(-enable-kvm -cpu host)
exec qemu-system-x86_64 "${KVM[@]}" -machine q35 -m 2048 -smp 2 \
    -drive if=pflash,format=raw,readonly=on,file="$CODE" \
    -drive if=pflash,format=raw,file="$W/vars.fd" \
    -device qemu-xhci -drive if=none,id=stick,format=raw,file="$W/stick.img" \
    -device usb-storage,drive=stick,removable=on \
    -drive if=none,id=nvme,format=raw,file="$W/internal.img" -device nvme,drive=nvme,serial=internal \
    -uuid ${QEMU_UUID:-6c1f2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f} \
    -netdev user,id=n0,hostfwd=tcp::8765-:8765 -device virtio-net-pci,netdev=n0 \
    -vnc :1 -serial file:"$W/serial.log" ${QEMU_EXTRA:-}
