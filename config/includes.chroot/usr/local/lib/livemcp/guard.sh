#!/bin/sh
# LiveMCP udev-Guard: setzt jedes neue Blockgerät, das nicht zum Stick gehört, schreibgeschützt,
# solange an der Konsole nicht freigegeben wurde. Aufruf aus udev: guard.sh <kernelname>
[ "$(cat /run/livemcp/protection 2>/dev/null)" = unlocked ] && exit 0
k=$1
case "$k" in loop*|sr*|ram*|zram*|"") exit 0 ;; esac
src=$(findmnt -no SOURCE /run/live/medium 2>/dev/null)
stick=""
if [ -n "$src" ]; then
    stick=$(lsblk -no PKNAME "$src" 2>/dev/null | head -1)
    [ -n "$stick" ] || stick=${src#/dev/}
fi
# alle übergeordneten Disks dieses Geräts (auch durch LVM/LUKS hindurch)
for top in $(lsblk -nrso NAME,TYPE "/dev/$k" 2>/dev/null | awk '$2=="disk"{print $1}'); do
    [ -n "$stick" ] && [ "$top" = "$stick" ] && exit 0
done
blockdev --setro "/dev/$k" 2>/dev/null
exit 0
