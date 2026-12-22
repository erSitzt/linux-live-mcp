#!/bin/bash
# Läuft im (privilegierten) Build-Container. Ergebnis: /out/livemcp-amd64.iso
set -euo pipefail
MIRROR=${MIRROR:-http://deb.debian.org/debian/}
cd /build

lb config \
  --mode debian --distribution trixie --architectures amd64 \
  --archive-areas "main contrib non-free non-free-firmware" \
  --mirror-bootstrap "$MIRROR" --mirror-chroot "$MIRROR" --mirror-binary "$MIRROR" \
  --binary-image iso-hybrid \
  --bootloaders "grub-efi syslinux" \
  --uefi-secure-boot auto \
  --debian-installer none \
  --apt-recommends false \
  --firmware-chroot false --firmware-binary false \
  --memtest none \
  --cache-packages true \
  --iso-volume LIVEMCP --iso-application LiveMCP --iso-publisher LiveMCP \
  --bootappend-live "boot=live components live-media=/dev/livemcp-medium noresume raid=noautodetect initcall_debug log_buf_len=16M quiet loglevel=3 hostname=livemcp locales=de_DE.UTF-8 keyboard-layouts=de timezone=Europe/Berlin"

# Projekt-Overlay (Paketlisten, Hooks, Dateien)
cp -a /livemcp/config/. config/

# Bootloader: Menü mit kurzem Timeout, damit unbeaufsichtigte Neustarts durchlaufen
mkdir -p config/bootloaders
cp -a /usr/share/live/build/bootloaders/{grub-pc,isolinux,syslinux_common} config/bootloaders/
G=config/bootloaders/grub-pc
sed -i 's/^set default=0/set default=0\nset timeout=3\nset timeout_style=menu/' $G/config.cfg
sed -i '/^insmod play/d; /^play /d' $G/config.cfg
sed -i 's|^@LINUX_LIVE@|@LINUX_LIVE@\n\nmenuentry "LiveMCP ohne Datenpartition (nichts auf dem Stick anlegen)" {\n\tlinux @KERNEL_LIVE@ @APPEND_LIVE@ livemcp.nodata\n\tinitrd @INITRD_LIVE@\n}|' $G/grub.cfg
sed -i 's/^timeout 0/timeout 30/' config/bootloaders/isolinux/isolinux.cfg
grep -n timeout $G/config.cfg config/bootloaders/isolinux/isolinux.cfg

lb build 2>&1 | tee /out/build.log
iso=$(ls -1 /build/*.iso | head -1)
cp "$iso" /out/livemcp-amd64.iso
ls -la /out
