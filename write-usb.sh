#!/bin/bash
# Schreibt das LiveMCP-ISO auf einen USB-Stick und legt die Datenpartition (LMCPDATA) an.
#   sudo ./write-usb.sh out/livemcp-amd64.iso /dev/sdX
# Unter Windows: ISO mit Rufus ("DD-Modus") oder balenaEtcher schreiben – die Datenpartition
# legt das Live-System dann beim ersten Start selbst im freien Platz an.
set -euo pipefail
ISO=${1:?ISO-Datei angeben}; DEV=${2:?Zielgerät angeben, z.B. /dev/sdb}
[[ $EUID -eq 0 ]] || { echo "Bitte als root (sudo) ausführen."; exit 1; }
[[ -f $ISO ]] || { echo "$ISO nicht gefunden"; exit 1; }
[[ -b $DEV && $(lsblk -dno TYPE "$DEV") == disk ]] || { echo "$DEV ist kein Datenträger"; exit 1; }
if lsblk -nro MOUNTPOINTS "$DEV" | grep -qE '^/(boot|home|usr|var)?$'; then
    echo "$DEV enthält ein System-Dateisystem – Abbruch."; exit 1
fi
echo; lsblk -o NAME,SIZE,MODEL,TRAN,RM,MOUNTPOINTS "$DEV"; echo
[[ $(lsblk -dno TRAN "$DEV") == usb || $(lsblk -dno RM "$DEV") == 1 ]] || echo "WARNUNG: $DEV ist weder USB noch wechselbar!"
read -rp "ALLE Daten auf $DEV werden gelöscht. Zur Bestätigung den Gerätenamen ($DEV) eingeben: " ans
[[ $ans == "$DEV" ]] || { echo "Abgebrochen."; exit 1; }

umount "$DEV"?* 2>/dev/null || true
wipefs -aq "$DEV"
dd if="$ISO" of="$DEV" bs=4M conv=fsync oflag=direct status=progress
sync; partprobe "$DEV" 2>/dev/null || true; sleep 2

# Datenpartition im restlichen Platz
if [[ $(blkid -p -o value -s PTTYPE "$DEV") == gpt ]]; then sgdisk -e "$DEV" >/dev/null; fi
read -r start _ <<<"$(sfdisk -F "$DEV" | awk '$1 ~ /^[0-9]+$/ {l=$0} END{print l}')"
start=$(( (start + 2047) / 2048 * 2048 ))
before=$(lsblk -nrpo NAME "$DEV" | sort)
echo "start=$start, type=L" | sfdisk --append -q "$DEV"
partprobe "$DEV" 2>/dev/null || partx -a "$DEV" 2>/dev/null || true; udevadm settle
new=$(comm -13 <(echo "$before") <(lsblk -nrpo NAME "$DEV" | sort) | head -1)
mkfs.ext4 -q -F -L LMCPDATA "$new"
sync
echo; lsblk -o NAME,SIZE,FSTYPE,LABEL "$DEV"
echo "Fertig. Stick kann abgezogen werden."
