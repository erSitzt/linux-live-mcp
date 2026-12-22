# LiveMCP – Diagnose-Live-Stick mit MCP-Server

Minimales Debian-13-Live-System (trixie, amd64), das vom USB-Stick bootet und auf der zu
untersuchenden Hardware einen **MCP-Server mit voller root-Diagnose** bereitstellt. Eine KI wie
Claude Code verbindet sich übers Netzwerk und kann Boot-Zeiten und Hardwareprobleme analysieren,
das installierte System untersuchen und den Rechner gezielt neu starten. Der Stick bleibt dabei
immer zuerst in der UEFI-Bootreihenfolge.

```
┌──────────────── Rechner mit Problem ───────────────┐        ┌──── dein Rechner ────┐
│ USB-Stick: LiveMCP                                  │  LAN/  │ Claude Code           │
│  tty1: Statusmaske (IP, WLAN, Token, KI-Aktionen)   │◄──────►│  claude mcp add ...   │
│  livemcp-server :8765/mcp  (root, Bearer-Token)     │  WLAN  │                       │
│  /data (Partition LMCPDATA): Boot-Protokolle,       │        └───────────────────────┘
│        Journal, WLAN-Profile, Token, Job-Logs       │
│ interne Platte: installiertes System (ro/rw mount)  │
└─────────────────────────────────────────────────────┘
```

![Statusmaske](docs/konsole.png)

*English: a bootable Debian live USB stick that exposes an MCP server, so an AI assistant such as Claude Code
can diagnose boot-time and hardware problems on a PC. Local disks are write-protected by default. UI and docs are German.*

## Schnellstart: Bootstick erstellen

Gebraucht werden ein USB-Stick ab 4 GB (**wird komplett gelöscht**) und ein 64-Bit-PC mit UEFI.

1. Unter [Releases](../../releases/latest) `livemcp-amd64.iso` und `SHA256SUMS` herunterladen.
2. Prüfsumme vergleichen: `sha256sum -c SHA256SUMS --ignore-missing` (Linux) bzw.
   `Get-FileHash livemcp-amd64.iso` (PowerShell).
3. Auf den Stick schreiben:
   - **Windows/macOS:** [balenaEtcher](https://etcher.balena.io) – ISO wählen, Stick wählen, schreiben.
   - **Windows mit [Rufus](https://rufus.ie):** bei der Nachfrage unbedingt den **DD-Modus** wählen.
     Im ISO-Modus startet der Stick nicht. Ventoy wird nicht unterstützt.
   - **Linux:** `sudo bash write-usb.sh livemcp-amd64.iso /dev/sdX` (Skript liegt beim Release).
     Das Gerät vorher mit `lsblk` prüfen!
4. Rechner per Boot-Menü (F12/F8/Esc) vom Stick starten und verbinden, siehe [Benutzung](#benutzung).

Windows meldet danach evtl., der Stick müsse formatiert werden: **abbrechen**, er ist in Ordnung.

**Vorher wissen:** Das ist eine frühe Version, bisher nur in VMs (QEMU, Hyper-V) getestet. Zuerst einen Rechner mit
gesicherten Daten nehmen. Der MCP-Server gibt jedem mit dem Token root-Zugriff im Netzwerk, unverschlüsselt:
nur in vertrauenswürdigen Netzen einsetzen (siehe [Sicherheit](#sicherheit)).

## Bauen

Voraussetzung: Docker (der Build läuft in einem privilegierten `debian:trixie`-Container).

```bash
./build.sh                       # -> out/livemcp-amd64.iso  (~1 GB, 15-30 min beim ersten Mal)
# WSL ohne Docker-Desktop-Integration:
DOCKER="/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe" ./build.sh
```

Paket-Cache liegt im Docker-Volume `livemcp-apt-cache`, spätere Builds sind schneller.

## Auf den Stick schreiben (Details)

- **Linux:** `sudo ./write-usb.sh out/livemcp-amd64.iso /dev/sdX` – schreibt das ISO und legt die
  Datenpartition `LMCPDATA` (ext4) im restlichen Platz an.
- **Windows:** ISO mit Rufus (*DD-Modus*) oder balenaEtcher schreiben. Die Datenpartition legt das
  Live-System beim ersten Start automatisch im freien Platz des Sticks an (mind. 1 GiB frei).
  Abschaltbar über den Bootmenü-Eintrag „ohne Datenpartition“ (`livemcp.nodata`).

Secure Boot funktioniert (signiertes shim/grub von Debian). Bootmenü-Timeout: 3 s.

## Benutzung

1. Vom Stick booten (einmalig per Boot-Menü der Firmware, F12/F8/Esc o.ä.).
2. Auf tty1 erscheint die Maske: IP-Adressen, WLAN-Status, MCP-URL, Token, die letzten KI-Aktionen.
   Tasten: **W** WLAN verbinden · **N** Netzwerk bearbeiten · **S** root-Shell ·
   **U** Stick zuerst booten · **F** Platten freigeben/schützen · **Q** QR-Code zum Verbinden ·
   **T** neues Token · **R** Neustart · **P** Ausschalten.
   Ganz oben steht immer der Plattenschutz: **grüner Balken** = lokale Platten geschützt,
   **roter Balken** = beschreibbar (siehe [Schutz der lokalen Platten](#schutz-der-lokalen-platten)).
   Weitere Konsolen: Alt+F2 (Login `user` / `live`).
3. Verbinden – auf dem eigenen Rechner die Zeile von der Maske ausführen und den 6-stelligen
   Code vom Bildschirm eingeben:

   ```bash
   curl -s http://<IP>:8765/setup | bash          # Linux / macOS / WSL
   irm http://<IP>:8765/setup.ps1 | iex           # Windows PowerShell
   ```

   **Oder per QR-Code:** Taste **Q** zeigt einen QR-Code (`http://<IP>:8765/connect?code=…`).
   Scannen (Handy) oder URL im Browser öffnen → Seite mit fertigem `claude mcp add`-Befehl,
   JSON-Konfiguration und Token, jeweils mit Kopier-Button. Ohne Code fragt die Seite danach.

   Das Skript holt sich per Code das Token und trägt den Server mit
   `claude mcp add --scope user …` in Claude Code ein (ohne `claude` wird die JSON-Konfiguration
   für andere MCP-Clients ausgegeben). Jeder Code gilt einmal, nach 5 Fehlversuchen gibt es einen
   neuen, Versuche sind gedrosselt. Statt der IP geht auch `livemcp.local` (mDNS).
   Token, WLAN-Profile und Name bleiben über Neustarts gleich (Datenpartition) –
   die Verbindung muss also nur einmal eingerichtet werden.
4. In Claude z.B.: *„Analysiere, warum dieser Rechner so langsam bootet“* oder
   *„Prüfe die Hardware auf Fehler“*.

## MCP-Tools

| Tool | Zweck |
|---|---|
| `run_command` | Bash-Befehl als root (Timeout bis 15 min) – im Schutzmodus in der Sandbox |
| `disk_protection` | Schutzstatus: je Gerät Kernel-Schreibschutz, Mounts (ro/rw), Prozesse mit Zugriff |
| `start_job` / `job_status` / `stop_job` | lange Tests im Hintergrund (memtester, stress-ng, `smartctl -t long`, fio); Logs persistent |
| `read_file` / `write_file` | Dateien lesen/schreiben |
| `system_overview` | DMI/BIOS, CPU, RAM, Datenträger, PCI/USB mit Treibern, Netzwerk |
| `hardware_health` | SMART/NVMe, Sensoren, Akku, EDAC/rasdaemon (MCE), Kernel-Fehler, Throttling |
| `kernel_log` | dmesg gefiltert |
| `boot_analysis` | aktueller Boot: `systemd-analyze` (Firmware/Loader/Kernel/Userspace), blame, critical-chain, größte Lücken im Kernel-Log |
| `boot_history` | alle protokollierten Boots pro Rechner (Zeiten im Vergleich) |
| `boot_experiment` | Messreihe: BIOS-Einstellung ändern, mehrfach starten, Zeiten vergleichen (siehe unten) |
| `efi_boot_info` / `efi_set_boot` | UEFI-Einträge, BootOrder, BootNext, Stick-Erkennung, Secure Boot |
| `reboot` | Neustart auf Stick, einmalig auf einen anderen Eintrag (`BootNext`), ins Firmware-Setup, Ausschalten |
| `network_status` | Adressen, Routen, DNS, WLAN-Netze, Erreichbarkeit |
| `installed_systems` | interne Systeme finden (inkl. LVM, btrfs-Subvolumes, Windows, ESP), mounten – read-only **ohne Journal-Replay**; `luks_open` (im Schutzmodus `--readonly`) |
| `installed_boot_report` | Journal des installierten Systems: Boots, „Startup finished“, Fehler, wo ein Boot hängen blieb |
| `test_boot_installed` | automatischer Testboot des installierten Systems mit Rückkehr zum Stick (siehe unten) – braucht Freigabe |

### Boot-Reihenfolge und Neustart-Schleife

- Als Stick-Eintrag gilt der UEFI-Eintrag, mit dem die Firmware das Live-System gerade gebootet
  hat (`BootCurrent`, meist der automatisch erzeugte „UEFI: <USB-Stick>“-Eintrag) – der hat
  nachweislich funktioniert. Er wird an Position 1 der `BootOrder` gesetzt, damit jeder Neustart
  wieder vom Stick kommt, solange er steckt; ohne Stick bootet die Firmware einfach den nächsten
  Eintrag. Nur wenn die Firmware über einen temporären Eintrag gebootet hat (Einmal-Bootmenü
  mancher Hersteller), legt LiveMCP notfalls einen eigenen Eintrag „LiveMCP USB“ an.
- Der Stick setzt schon in der Initramfs eine **feste Machine-ID pro Rechner** (aus der
  DMI-Produkt-UUID). Das persistente Journal eines Rechners bleibt so über Neustarts zusammen:
  `journalctl --list-boots` und `journalctl -b -1` funktionieren, verschiedene Rechner auf
  demselben Stick bleiben getrennt. Ohne gültige UUID (z.B. QEMU ohne `-uuid`) gibt es wie
  üblich eine zufällige ID.
- **Stick-Boots** werden nach jedem Start automatisch protokolliert
  (`/data/livemcp/hosts/<rechner>/boots/<zeit>/`: systemd-analyze, Firmware-Zeiten aus der
  ACPI-FPDT-Tabelle (Reset → Bootloader → ExitBootServices, sofern die Firmware sie liefert), dmesg,
  Warnungen, PCI/USB, efibootmgr). `boot_history` vergleicht sie – so lassen sich
  Firmware-/POST-Zeiten und Hardware-Initialisierung über viele Neustarts beobachten.
- **Testboot des installierten Linux** (`test_boot_installed`): Die KI mountet das installierte
  System schreibbar, legt dort eine *einmalige* Unit `livemcp-return.service` an und setzt
  `BootNext` auf dessen Eintrag. Nach dem Neustart bootet das installierte System normal, die Unit
  wartet bis der Boot fertig ist (max. 15 min – hängt er, wird trotzdem gesammelt), schreibt
  `systemd-analyze time/blame/critical-chain`, fehlgeschlagene Units, Warnungen und dmesg nach
  `/var/log/livemcp/<zeit>/`, **entfernt sich selbst** und startet neu → wieder Stick. Danach liest
  `installed_boot_report` alles aus. So kann die KI Änderungen am installierten System
  vornehmen und deren Wirkung auf die Bootzeit vollautomatisch messen.
- Grenzen: Legacy-BIOS/CSM hat keine per OS änderbare Bootreihenfolge. Manche Firmware
  entfernt Einträge für Wechselmedien oder ignoriert `BootNext` – dann im Setup
  „USB zuerst“ einstellen (`reboot target=firmware_setup` öffnet es direkt).
  Hängt das installierte System vor `multi-user.target` komplett, muss einmal von Hand
  neu gestartet werden; die Analyse des hängenden Boots geht danach trotzdem über das Journal.

### Langsame Firmware: Ausschlussverfahren

Vergeht die Zeit schon vor Linux, hilft nur Abschalten und Vergleichen. `boot_experiment` führt die Messreihe:

1. Etikett „Ausgangszustand“ setzen und mindestens dreimal vom Stick starten.
2. Nächstes Etikett setzen (z.B. „Thunderbolt aus“), `reboot` mit `firmware_setup` ins BIOS, **genau eine**
   Einstellung ändern, wieder mindestens dreimal starten.
3. `compare` zeigt Median, Streuung, Bewertung und welche PCI-Geräte verschwunden sind (hat die
   Einstellung gegriffen?). Danach die Einstellung zurückstellen und die nächste prüfen.

Der erste Start nach einer Änderung zählt nicht mit, weil die Firmware dann oft neu initialisiert. Liefert das
BIOS keine FPDT-Zeiten, wird ersatzweise vom Neustart-Befehl bis zum Kernelstart gemessen.

**Vor BIOS-Änderungen:** Bei BitLocker oder LUKS mit TPM den Wiederherstellungsschlüssel bereithalten.
TPM, Secure Boot und SATA-/RAID-/VMD-Modus nicht verändern.

## Schutz der lokalen Platten

**Standard bei jedem Start: Die Datenträger des Rechners werden nicht verändert.** Das ist keine Bitte
an die KI, sondern wird technisch durchgesetzt. Es gibt mehrere Ebenen:

1. **Schon beim Booten** wird keine interne Platte angefasst: live-boot sucht sein Medium nur noch
   auf dem Stick (`live-media=/dev/livemcp-medium`). Ein Build-Patch verhindert den Rückfall
   auf das Durchprobieren aller Partitionen, das sonst ext4-/XFS-Journale zurückspielen würde.
   Kein Resume aus Swap (`noresume`), keine automatische RAID- oder LVM-Aktivierung.
2. **Kernel-Schreibschutz** (`blockdev --setro`) für alle Datenträger außer dem Stick, gesetzt in
   der Initramfs, bevor das System startet. Später auftauchende Geräte (USB-Platten,
   LVM-/LUKS-Volumes) setzt eine udev-Regel ebenfalls schreibgeschützt.
3. **Sandbox für alles, was die KI ausführt** (`run_command`, `start_job`, `write_file`):
   systemd-Unit mit nur lesbarem System (beschreibbar sind nur `/tmp`, `/root` und
   `/data/livemcp/work`), Geräte nur lesend, ohne `CAP_SYS_ADMIN`/`CAP_SYS_RAWIO`/Modulladen und
   ohne Zugriff auf systemd/D-Bus/udev. Sie kann den Schreibschutz also nicht aufheben, nichts
   mounten, keine Dienste steuern, keine EFI-Variablen oder sysfs-Werte ändern und die Konsole nicht
   fälschen. Die Bootreihenfolge ändert nur das dafür vorgesehene Tool `efi_set_boot`.
   Lesende Diagnose funktioniert normal (`dd` lesen, `smartctl`, `nvme`, `lshw`, `journalctl`,
   `efibootmgr` …). Nicht verfügbar ist `rdmsr` (braucht `CAP_SYS_RAWIO`).
4. **Server-Tools** verweigern im Schutzmodus schreibbares Mounten und den Testboot und melden
   der KI, dass nur der Mensch an der Konsole freigeben kann.

**Anzeige:** Die Maske zeigt ganz oben einen grünen Balken (geschützt) oder einen roten Balken
(beschreibbar, mit Dauer). Darunter steht jede lokale Platte mit Partitionen, LVM und LUKS, jeweils
mit Schreibschutz, Mountpunkt (*nur lesend* / *SCHREIBEND*) und den Prozessen, die gerade darauf
zugreifen (lesend/schreibend). Aktionen im freigegebenen Zustand werden mit `[FREI]` protokolliert.

**Freigabe nur physisch an der Konsole:** Taste **F**. Dann folgen ein roter Warnbildschirm mit den
betroffenen Datenträgern, das Wort `FREIGEBEN` zum Eintippen und die Wahl, wie lange:
**[1] bis zum Neustart** (empfohlen) oder **[2] dauerhaft**. Dauerhaft gilt auch nach Neustarts,
etwa für Testboot-Zyklen, bis wieder geschützt wird. Für die Freigabe gibt es bewusst kein
MCP-Tool. Die dauerhafte Freigabe gilt nur für den Rechner, an dem sie erteilt wurde: An einem
anderen Rechner startet der Stick geschützt und verwirft sie. Erneutes **F** schützt sofort wieder: Schreibende Mounts werden auf nur-lesend
umgestellt, danach wird der Kernel-Schreibschutz gesetzt.

Grenzen: Gegen jemanden, der an der Konsole sitzt (Taste **S** = root-Shell), schützt das nicht.
Ein Fehler im Kernel oder in einem Gerätetreiber liegt außerhalb dieser Ebenen.

## Sicherheit

Der MCP-Server ist eine root-Shell im Netzwerk, geschützt nur durch das Bearer-Token (HTTP,
unverschlüsselt). Im Schutzmodus ist sie auf Lesen beschränkt (siehe oben); nach einer Freigabe ist
sie vollwertig. Nur in vertrauenswürdigen Netzen verwenden; das Token wird auf dem Bildschirm
angezeigt und kann mit **T** erneuert werden. Für fremde Netze: SSH-Tunnel oder WireGuard
davorsetzen.

## Projektstruktur

```
build.sh, write-usb.sh, test-qemu.sh, make-disk-image.sh, hyperv-test.ps1
builder/Dockerfile, builder/lb-build.sh          live-build-Konfiguration
config/package-lists/livemcp.list.chroot         Pakete
config/hooks/normal/9100-livemcp.hook.chroot     Units aktivieren, Feinschliff
config/includes.chroot/usr/local/lib/livemcp/
    livemcp.py      MCP-Server (nur Python-Stdlib), Konsolenstatus, Boot-Protokoll
    prepare.sh      Datenpartition finden/anlegen, Persistenz, Token
    console.sh      Maske auf tty1 (inkl. Freigabe-Dialog)
    guard.sh        udev-Guard: neue Datenträger schreibgeschützt
    patch-live-boot.py  Build-Patch: live-boot sucht nur auf dem Stick
config/includes.chroot/etc/initramfs-tools/scripts/init-bottom/
    livemcp-protect     Schreibschutz für alle Nicht-Stick-Datenträger (Initramfs)
    livemcp-machine-id  feste Machine-ID aus der DMI-UUID
config/includes.chroot/etc/systemd/system/       livemcp-prepare/-server/-bootrecord, getty@tty1-Override
```

## Getestet (QEMU/OVMF, KVM)

Boot vom Stick in ~30 s, automatische Datenpartition, Konsolenmaske inkl. Tasten, alle Tools,
BootOrder/BootNext, Neustart-Rückkehr, und der komplette `test_boot_installed`-Zyklus gegen ein
installiertes Debian mit absichtlich langsamem Dienst (wurde in blame/critical-chain korrekt
gefunden, Unit hat sich selbst entfernt, System kam automatisch zum Stick zurück).
Noch nicht auf echter Hardware getestet (WLAN-Firmware, Secure Boot, herstellerspezifisches NVRAM-Verhalten).

Außerdem: Messreihe mit künstlich gebremster Firmware und ein simulierter Controller mit Treiber-Timeout
(beide richtig erkannt), Plattenschutz mit ext4, XFS, btrfs und LVM (Prüfsumme der Platte unverändert).

## Bekannte Grenzen

- `reboot` und `efi_set_boot` funktionieren auch im Schutzmodus. Startet der Rechner danach sein eigenes System,
  schreibt dieses ganz normal auf seine Platte.
- Nach einem Absturz kann ein XFS-Dateisystem leer oder unvollständig aussehen, weil das Journal zum Schutz nicht
  zurückgespielt wird. Das ist kein Datenverlust, also nicht „reparieren“.
- Manche Programme (z.B. `sgdisk --zap-all`) melden Erfolg, obwohl der Schreibschutz sie blockiert hat.
- Laufwerksbefehle wie Secure Erase und RAID-Controller sind nicht auf echter Hardware geprüft.
- `write-usb.sh` ist nicht mit einem echten Stick getestet. Im Zweifel balenaEtcher verwenden.

## Virtuelle Maschinen / Hyper-V

`./make-disk-image.sh out/livemcp-amd64.iso out/stick.vhdx [4G] [token]` erzeugt aus dem ISO ein
„USB-Stick“-Image mit fertiger Datenpartition (`.vhdx`, `.vdi`, `.qcow2` oder raw), optional mit
vorgegebenem Token. Für Hyper-V (als Administrator):

```powershell
.\hyperv-test.ps1 -Vhdx C:\pfad\stick.vhdx            # Gen2-VM mit Secure Boot anlegen + starten
.\hyperv-test.ps1 -Vhdx C:\pfad\stick.vhdx -Remove    # wieder entfernen
```

Getestet: Boot mit Secure Boot (Microsoft-UEFI-CA), Stick-Eintrag „EFI SCSI Device“, Neustart
und Persistenz, Pairing von Windows aus. KVP-Daemon (IP-Anzeige im Hyper-V-Manager) läuft,
die IP erscheint im Hyper-V-Manager.
Hinweis: VMs am „Default Switch“ sind vom Windows-Host erreichbar, aus WSL2 (NAT) meist nicht –
Claude Code dann unter Windows verbinden.

## Testen mit QEMU

`./test-qemu.sh out/livemcp-amd64.iso` (braucht `qemu-system-x86` und `ovmf`) startet das Image
als USB-Stick mit UEFI und persistentem NVRAM plus leerer interner NVMe; MCP auf
`localhost:8765`, Bildschirm per VNC auf `localhost:5901`.

## Enthaltene Software

Das ISO besteht aus unveränderten Paketen von Debian 13, einschließlich unfreier Firmware für WLAN, Grafik und CPU.
Einzige Anpassung ist ein kleiner Patch an live-boot (`patch-live-boot.py`). Die Pakete stehen unter ihren jeweiligen
Lizenzen (im System unter `/usr/share/doc/*/copyright`). Die genaue Paketliste liegt jedem Release bei, die Quelltexte
gibt es bei [Debian](https://www.debian.org/distrib/packages) und [snapshot.debian.org](https://snapshot.debian.org).
