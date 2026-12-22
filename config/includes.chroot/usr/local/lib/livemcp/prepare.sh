#!/bin/bash
# LiveMCP: Datenpartition (Label LMCPDATA) finden oder beim ersten Start im freien Platz des
# Sticks anlegen, persistente Verzeichnisse einbinden (WLAN-Profile, Journal) und Token bereitstellen.
# Abschalten der automatischen Partitionierung: Bootparameter livemcp.nodata
set -u
LABEL=LMCPDATA
MNT=/data
D=$MNT/livemcp
RUN=/run/livemcp
MIN_FREE_SECTORS=$((1024 * 1024 * 2))   # 1 GiB in 512-Byte-Sektoren
log() { echo "livemcp-prepare: $*"; }

mkdir -p "$MNT" "$RUN"
echo no > "$RUN/persistent"
[[ -s $RUN/protection ]] || echo protected > "$RUN/protection"

# Der Stick selbst muss beschreibbar sein (Datenpartition); die Initramfs schützt im Zweifel alles.
medium=$(findmnt -no SOURCE /run/live/medium 2>/dev/null)
if [[ $medium == /dev/* ]]; then
    sd=$(lsblk -no PKNAME "$medium" 2>/dev/null | head -1); sd=/dev/${sd:-${medium#/dev/}}
    for n in $(lsblk -nrpo NAME "$sd"); do blockdev --setrw "$n" 2>/dev/null; done
fi

find_data() { blkid -L "$LABEL" 2>/dev/null | head -1; }

create_data_partition() {
    local src disk name pttype free_line start size before after newpart
    src=$(findmnt -no SOURCE /run/live/medium 2>/dev/null) || return 1
    [[ $src == /dev/* ]] || return 1
    disk=$(lsblk -no PKNAME "$src" 2>/dev/null | head -1)
    disk=/dev/${disk:-${src#/dev/}}
    name=${disk#/dev/}
    case $name in sr*|loop*|zram*) log "Medium $disk ist nicht partitionierbar"; return 1;; esac
    [[ $(cat /sys/block/$name/ro 2>/dev/null) == 0 ]] || { log "$disk ist schreibgeschützt"; return 1; }
    pttype=$(blkid -p -o value -s PTTYPE "$disk")
    [[ $pttype == dos || $pttype == gpt ]] || { log "unbekannte Partitionstabelle '$pttype' auf $disk"; return 1; }
    [[ $pttype == gpt ]] && sgdisk -e "$disk" >/dev/null 2>&1     # GPT-Backup-Header ans echte Ende verschieben
    # größter freier Bereich am Ende
    free_line=$(sfdisk -F "$disk" 2>/dev/null | awk '$1 ~ /^[0-9]+$/ {l=$0} END{print l}')
    [[ -n $free_line ]] || { log "kein freier Platz auf $disk"; return 1; }
    read -r start _ size _ <<<"$free_line"
    (( size >= MIN_FREE_SECTORS )) || { log "zu wenig freier Platz auf $disk ($size Sektoren)"; return 1; }
    start=$(( (start + 2047) / 2048 * 2048 ))                    # 1-MiB-Ausrichtung
    before=$(lsblk -nrpo NAME "$disk" | sort)
    log "lege Datenpartition auf $disk ab Sektor $start an"
    echo "start=$start, type=L" | sfdisk --append --no-reread --no-tell-kernel -q "$disk" || return 1
    partx -a "$disk" 2>/dev/null; udevadm settle -t 10   # kein partx -u: würde die überlappende ESP entfernen
    after=$(lsblk -nrpo NAME "$disk" | sort)
    newpart=$(comm -13 <(echo "$before") <(echo "$after") | head -1)
    [[ -b $newpart ]] || { log "neue Partition nicht gefunden"; return 1; }
    mkfs.ext4 -q -F -L "$LABEL" "$newpart" && log "Datenpartition $newpart erstellt"
}

dev=""
for _ in 1 2 3 4 5 6 7 8 9 10; do dev=$(find_data); [[ -n $dev ]] && break; sleep 0.5; done
if [[ -z $dev && " $(cat /proc/cmdline) " != *" livemcp.nodata "* ]]; then
    create_data_partition && dev=$(find_data)
fi

if [[ -n $dev ]]; then
    e2fsck -p "$dev" >/dev/null 2>&1
    if mount -o noatime "$dev" "$MNT"; then
        echo yes > "$RUN/persistent"
        echo "$dev" > "$RUN/data-device"
        log "Datenpartition $dev unter $MNT eingebunden"
    fi
fi

mkdir -p "$D"/{nm-connections,journal,hosts,jobs}
chmod 700 "$D" "$D/nm-connections"

if [[ $(cat "$RUN/persistent") == yes ]]; then
    mkdir -p /etc/NetworkManager/system-connections /var/log/journal
    mount --bind "$D/nm-connections" /etc/NetworkManager/system-connections
    mount --bind "$D/journal" /var/log/journal
fi

if [[ ! -s $D/token ]]; then
    head -c 24 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n' > "$D/token"
    echo >> "$D/token"
fi
chmod 600 "$D/token"
ln -sfn "$D/token" "$RUN/token"

# Plattenschutz anwenden (Standard: geschützt; dauerhaft freigegeben nur, wenn an der Konsole gewählt)
python3 /usr/local/lib/livemcp/livemcp.py boot-protection
exit 0
