#!/bin/bash
# LiveMCP Konsolenmaske auf tty1 (ersetzt den Login-Prompt).
export LANG=${LANG:-C.UTF-8} TERM=${TERM:-linux}
CTL="python3 /usr/local/lib/livemcp/livemcp.py"
dmesg -n 3 2>/dev/null
setterm --blank 0 --powersave off 2>/dev/null

confirm() {
    clear
    read -rp "$1 [j/N] " ans
    [[ $ans == [jJyY]* ]]
}

pause() { echo; read -rsn1 -p "Taste drücken ..."; }

clear
while true; do
    $CTL console-status 2>/dev/null || echo "Status nicht verfügbar"
    read -rsn1 -t 5 key || continue
    case ${key,,} in
        w) nmtui-connect; clear ;;
        n) nmtui; clear ;;
        s) clear; echo "Root-Shell. 'exit' kehrt zur Maske zurück."; bash -l; clear ;;
        u) clear; $CTL stick-first; pause; clear ;;
        q) clear
           url=$($CTL connect-url)
           if [[ -n $url ]]; then
               # Konsolenschrift hat keine Halbblöcke: 1 Modul = "██" (8x16-Zeichen -> quadratisch),
               # schwarz auf weiß
               qrencode -t ASCII -m 2 "$url" | sed 's/#/█/g; s/^/\x1b[30;107m/; s/$/\x1b[0m/' | sed 's/^/  /'
               echo; echo "  Scannen oder im Browser öffnen:"; echo "  $url"
               echo; echo "  Der Code gilt einmal. Die Seite zeigt Befehl und Token für Claude Code."
           else
               echo "Keine Netzwerkverbindung – erst [W] WLAN oder Kabel verbinden."
           fi
           pause; clear ;;
        f) clear
           if [[ $(cat /run/livemcp/protection 2>/dev/null) == unlocked ]]; then
               echo "Schreibschutz wird wieder aktiviert ..."; echo
               $CTL protect
               pause
           else
               printf '\e[1;97;41m%-78s\e[0m\n' "  ACHTUNG: LOKALE DATENTRÄGER ZUM SCHREIBEN FREIGEBEN"
               echo
               $CTL disk-list
               echo
               printf '\e[1;31m%s\e[0m\n' \
                 "Nach der Freigabe kann die KI - und jeder mit dem Zugangstoken - auf diesen" \
                 "Datenträgern Dateien, Partitionen, Bootloader und Dateisysteme VERÄNDERN ODER" \
                 "LÖSCHEN. Solche Änderungen sind NICHT rückgängig zu machen." \
                 "Vorher ein Backup anlegen!"
               echo
               read -rp "Zum Freigeben FREIGEBEN eintippen (alles andere bricht ab): " ans
               if [[ $ans == FREIGEBEN ]]; then
                   echo
                   echo "  [1] bis zum nächsten Neustart (empfohlen)"
                   echo "  [2] dauerhaft – nur dieser Rechner, auch nach Neustarts, bis wieder geschützt wird"
                   read -rp "Wie lange? [1/2]: " d
                   if [[ $d == 2 ]]; then $CTL unlock --persistent; else $CTL unlock; fi
               else
                   echo "Abgebrochen – die Datenträger bleiben geschützt."
               fi
               pause
           fi
           clear ;;
        t) confirm "Neues Token erzeugen? Verbundene Clients müssen neu eingerichtet werden." && $CTL new-token >/dev/null; clear ;;
        r) confirm "Neu starten (Stick bleibt zuerst in der Bootreihenfolge)?" && { $CTL stick-first; efibootmgr -q -N 2>/dev/null; systemctl reboot; }; clear ;;
        p) confirm "Ausschalten?" && systemctl poweroff; clear ;;
    esac
done
