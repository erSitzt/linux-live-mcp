#!/usr/bin/env python3
"""
LiveMCP – MCP-Server (Streamable HTTP, zustandslos) für Hardware- und Boot-Diagnose
auf einem Live-USB-System. Läuft als root, nutzt nur die Python-Standardbibliothek.

  livemcp.py serve            MCP-Server starten (Port 8765, Pfad /mcp, Bearer-Token)
  livemcp.py console-status   Statusblock für die Konsolenmaske ausgeben
  livemcp.py record-boot      aktuellen Boot auf der Datenpartition protokollieren
  livemcp.py stick-first      Stick an die erste Stelle der UEFI-BootOrder setzen
  livemcp.py new-token        neues Zugriffstoken erzeugen
"""
import datetime
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.1.0"
PORT = int(os.environ.get("LIVEMCP_PORT", "8765"))
DATA = pathlib.Path(os.environ.get("LIVEMCP_DATA", "/data/livemcp"))
RUN = pathlib.Path(os.environ.get("LIVEMCP_RUN", "/run/livemcp"))
TOKEN_LINK = RUN / "token"
ACTIVITY = RUN / "activity.log"
MNT_BASE = pathlib.Path("/mnt/livemcp")
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_OUT = 150_000
EFI_GLOBAL = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
ESP_TYPES = {"0xef", "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"}
LINUX_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "jfs", "reiserfs"}

INSTRUCTIONS = """\
Du bist mit "LiveMCP" verbunden: ein Debian-Live-System (root), das von einem USB-Stick
direkt auf der zu untersuchenden Hardware läuft. Ziel: Boot-Zeit- und Hardwareprobleme
dieses Rechners finden und lösen.

Vorgehen:
- Überblick: system_overview, hardware_health, boot_analysis (aktueller Stick-Boot inkl.
  Firmware-/Loader-Zeit), boot_history (frühere Boots, persistent auf dem Stick).
- Langsame FIRMWARE-Zeit (vor Linux; boot_analysis/FPDT): Linux sieht die Ursache nicht. Ausschlussverfahren
  mit boot_experiment: zuerst 'Ausgangszustand' mit 3 Starts messen, dann mit dem Nutzer eine BIOS-Einstellung
  nach der anderen abschalten (je 3 Starts, danach zurückstellen). Reihenfolge nach Verdacht: Thunderbolt/USB4,
  Netzwerk-/PXE-Boot, zusätzliche Controller, Kartenleser, WLAN/BT, Audio; externe Geräte und Docks zuerst
  abziehen. VOR der ersten BIOS-Änderung fragen, ob BitLocker/LUKS mit TPM aktiv ist (Wiederherstellungsschlüssel
  bereithalten). NICHT abschalten lassen: TPM, Secure Boot, SATA-/RAID-/VMD-Modus, die einzige Grafik, den
  USB-Controller von Stick und Tastatur. Der Nutzer notiert jede Originaleinstellung.
- Installiertes System: installed_systems(action=detect) -> mount (standardmäßig nur lesend,
  ohne Journal-Replay) -> installed_boot_report (Journal des installierten Systems).
- Testboot des installierten Systems: installed_systems(mount, rw=true) -> test_boot_installed.
  Setzt BootNext auf den Eintrag des installierten Systems, hält den Stick an erster Stelle der
  BootOrder und installiert dort eine einmalige Unit, die nach dem Boot systemd-analyze & Co.
  nach /var/log/livemcp/ schreibt und zurück auf den Stick rebootet. Danach erneut mounten und
  installed_boot_report aufrufen.
- reboot trennt die Verbindung. Danach 1-5 Minuten warten und erneut versuchen (der Server
  ist zustandslos; Token und mDNS-Name livemcp.local bleiben gleich).
- Das Journal des Sticks ist pro Rechner persistent (feste Machine-ID aus der DMI-UUID):
  journalctl --list-boots / journalctl -b -1 zeigen frühere Stick-Boots dieses Rechners.
- Lang laufende Tests (memtester, stress-ng, smartctl -t long, fio): start_job / job_status.
- PLATTENSCHUTZ: Standardmäßig sind alle lokalen Datenträger im Kernel schreibgeschützt und deine
  Befehle laufen in einer Sandbox (System nur lesbar, kein mount/systemctl). Schreibzugriff kann nur
  der Nutzer an der Konsole freigeben – nicht per Tool. Status: disk_protection. Wenn eine Aufgabe
  Schreibzugriff braucht (Reparatur, Testboot), erkläre dem Nutzer genau was und warum, und bitte ihn
  um die Freigabe. Danach nur das Besprochene tun.
- run_command ist eine root-Shell (im Schutzmodus eingeschränkt). Änderungen an internen Datenträgern, Firmware oder
  NVRAM nur nach Rückfrage beim Nutzer, außer der Nutzer hat sie ausdrücklich erlaubt.
"""


# --------------------------------------------------------------------------- helpers

def dec(b):
    if isinstance(b, bytes):
        return b.decode("utf-8", "replace")
    return b or ""


def sh(cmd, timeout=60, stdin=None):
    """cmd als str -> bash -c, als Liste -> direkt. Liefert (rc, stdout, stderr)."""
    args = ["/bin/bash", "-c", cmd] if isinstance(cmd, str) else [str(c) for c in cmd]
    try:
        p = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
    except OSError as e:
        return 127, "", str(e)
    bufs = {"o": bytearray(), "e": bytearray()}

    def reader(stream, key):
        for chunk in iter(lambda: stream.read1(65536), b""):
            bufs[key] += chunk

    threads = [threading.Thread(target=reader, args=(p.stdout, "o"), daemon=True),
               threading.Thread(target=reader, args=(p.stderr, "e"), daemon=True)]
    for t in threads:
        t.start()
    if stdin is not None:
        try:
            p.stdin.write(stdin.encode())
            p.stdin.close()
        except OSError:
            pass
    note = ""
    try:
        rc = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        rc = 124
        note = f"\n[livemcp] Timeout nach {timeout}s – Prozessgruppe beendet."
    # Hintergrundprozesse (cmd &) können die Pipes offen halten: nur kurz nachlesen
    deadline = time.time() + 2
    for t in threads:
        t.join(timeout=max(0, deadline - time.time()))
    return rc, dec(bytes(bufs["o"])), dec(bytes(bufs["e"])) + note


def out(cmd, timeout=30):
    return sh(cmd, timeout)[1].strip()


def clip(text, limit=MAX_OUT):
    if len(text) <= limit:
        return text
    head, tail = text[: int(limit * 0.4)], text[-int(limit * 0.6):]
    return f"{head}\n\n[... {len(text) - len(head) - len(tail)} Zeichen gekürzt ...]\n\n{tail}"


def section(title, cmd, timeout=30):
    rc, o, e = sh(cmd, timeout)
    body = (o.rstrip() + ("\n" + e.rstrip() if e.strip() else "")).strip("\n")
    shown = cmd if isinstance(cmd, str) else " ".join(cmd)
    return f"### {title}\n$ {shown}\n{body or '(keine Ausgabe)'}" + (f"\n[exit {rc}]" if rc else "") + "\n"


def readf(path, default=""):
    try:
        return pathlib.Path(path).read_text(errors="replace").strip()
    except OSError:
        return default


def hexnum(v):
    v = str(v).strip().upper()
    if v.startswith("BOOT"):
        v = v[4:]
    if not re.fullmatch(r"[0-9A-F]{1,4}", v):
        raise ValueError(f"Ungültige Boot-Nummer: {v!r} (erwartet z.B. 0003)")
    return v.zfill(4)


def is_persistent():
    return readf(RUN / "persistent") == "yes"


def current_token():
    try:
        return TOKEN_LINK.read_text().strip()
    except OSError:
        return ""


def write_token():
    tok = secrets.token_urlsafe(24)
    target = DATA / "token"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(tok + "\n")
    target.chmod(0o600)
    RUN.mkdir(parents=True, exist_ok=True)
    if TOKEN_LINK.is_symlink() or TOKEN_LINK.exists():
        TOKEN_LINK.unlink()
    TOKEN_LINK.symlink_to(target)
    return tok


def log_activity(text):
    try:
        RUN.mkdir(parents=True, exist_ok=True)
        mark = "" if readf(RUN / "protection") != "unlocked" else "[FREI] "
        line = f"{time.strftime('%H:%M:%S')} {mark}{text}".replace("\n", " ")[:200]
        lines = ACTIVITY.read_text().splitlines()[-200:] if ACTIVITY.exists() else []
        lines.append(line)
        ACTIVITY.write_text("\n".join(lines) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- durations

_DUR = r"(?:[\d.]+\s*(?:h|min|ms|us|µs|s)\s*)+"


def parse_dur(s):
    mult = {"h": 3600, "min": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "µs": 1e-6}
    return sum(float(n) * mult[u] for n, u in re.findall(r"([\d.]+)\s*(h|min|ms|us|µs|s)\b", s))


def parse_startup(text):
    """'Startup finished in 3.1s (firmware) + ... = 20s' -> {firmware: 3.1, ..., total: 20}"""
    res = {}
    line = next((l for l in text.splitlines() if "Startup finished" in l), "")
    for dur, phase in re.findall(rf"({_DUR})\((\w[\w ]*)\)", line):
        res[phase.strip()] = round(parse_dur(dur), 3)
    m = re.search(rf"=\s*({_DUR})", line)
    if m:
        res["total"] = round(parse_dur(m.group(1)), 3)
    return res


# --------------------------------------------------------------------------- EFI / stick

def efi_available():
    return os.path.isdir("/sys/firmware/efi")


def secure_boot_state():
    try:
        b = open(f"/sys/firmware/efi/efivars/SecureBoot-{EFI_GLOBAL}", "rb").read()
        return "an" if b and b[-1] == 1 else "aus"
    except OSError:
        return "aus (nicht unterstützt)" if efi_available() else "kein UEFI"


def efi_entries():
    rc, o, e = sh(["efibootmgr", "-v"], 20)
    info = {"ok": rc == 0, "raw": (o + e).strip(), "BootCurrent": None, "BootNext": None,
            "Timeout": None, "BootOrder": [], "entries": []}
    for line in o.splitlines():
        m = re.match(r"^(BootCurrent|BootNext|Timeout|BootOrder):\s*(.*)$", line)
        if m:
            k, v = m.groups()
            info[k] = [x.upper() for x in v.split(",") if x] if k == "BootOrder" else v.strip().upper()
            continue
        m = re.match(r"^Boot([0-9A-Fa-f]{4})(\*?)\s+(.*)$", line)
        if m:
            num, active, rest = m.groups()
            parts = re.split(r"\t|\s{2,}", rest, maxsplit=1)
            info["entries"].append({"num": num.upper(), "active": bool(active),
                                    "label": parts[0].strip(),
                                    "path": parts[1].strip() if len(parts) > 1 else ""})
    return info


def live_medium():
    """(disk, partition) des Live-Mediums, z.B. ('/dev/sdb', '/dev/sdb1')."""
    src = out(["findmnt", "-no", "SOURCE", "/run/live/medium"])
    if not src.startswith("/dev/"):
        return None, None
    pk = out(["lsblk", "-no", "PKNAME", src]).splitlines()
    disk = "/dev/" + pk[0].strip() if pk and pk[0].strip() else src
    return disk, src


def lsblk_json(*devs, cols="NAME,TYPE,SIZE,FSTYPE,LABEL,UUID,PARTN,PARTTYPE,PARTTYPENAME,PARTUUID,PTUUID,PTTYPE,MOUNTPOINTS,MODEL,TRAN,RM,RO"):
    rc, o, e = sh(["lsblk", "-J", "-p", "-o", cols, *devs], 20)
    try:
        return json.loads(o).get("blockdevices", [])
    except ValueError:
        return []


def flatten(devs, parent=None):
    for d in devs:
        d = dict(d)
        d["_parent"] = parent
        yield d
        yield from flatten(d.get("children") or [], d)


def stick_esp():
    """EFI-Partition des Sticks direkt aus der Partitionstabelle (die ESP eines Hybrid-ISOs
    überlappt die ISO-Partition und fehlt deshalb oft in der Kernel-Tabelle)."""
    disk, _ = live_medium()
    if not disk:
        return None
    try:
        pt = json.loads(sh(["sfdisk", "-J", disk], 20)[1])["partitiontable"]
    except (ValueError, KeyError):
        return {"disk": disk, "part": None}
    for p in pt.get("partitions", []):
        if str(p.get("type", "")).lower() in ("ef", "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"):
            return {"disk": disk, "part": p["node"], "partn": int(re.findall(r"(\d+)$", p["node"])[0]),
                    "partuuid": (p.get("uuid") or "").lower(),
                    "ptuuid": (pt.get("id") or "").lower().replace("0x", ""), "pttype": pt.get("label")}
    return {"disk": disk, "part": None}


def entry_matches_esp(entry, esp):
    if not esp or not esp.get("part"):
        return False
    m = re.search(r"HD\((\d+),(GPT|MBR),([0-9A-Fa-fx-]+)", entry.get("path", ""))
    if not m:
        return False
    n, kind, ident = m.groups()
    if int(n) != esp["partn"]:
        return False
    if kind == "GPT":
        return ident.lower() == esp["partuuid"]
    try:
        return int(ident, 16) == int(esp["ptuuid"].replace("-", ""), 16)
    except ValueError:
        return False


OWN_LABEL = "LiveMCP USB"


def stick_entry(info=None, esp=None):
    """Boot-Eintrag des Sticks. Erste Wahl ist BootCurrent: Dieses System läuft immer vom Stick,
    also hat genau dieser Eintrag nachweislich funktioniert (meist der von der Firmware
    automatisch angelegte USB-Eintrag). Nur wenn die Firmware einen temporären Eintrag benutzt
    hat (Einmal-Bootmenü mancher Hersteller), wird ein HD()-Eintrag zur ESP des Sticks gesucht."""
    info = info or efi_entries()
    nums = [e["num"] for e in info["entries"]]
    if info.get("BootCurrent") in nums:
        return info["BootCurrent"]
    esp = esp if esp is not None else stick_esp()
    for e in info["entries"]:
        if entry_matches_esp(e, esp):
            return e["num"]
    return None


def ensure_stick_first(create=True):
    if not efi_available():
        return False, "Kein UEFI-Boot – BootOrder ist nur im BIOS-Setup änderbar (Legacy/CSM)."
    info = efi_entries()
    msgs = []
    num = stick_entry(info, {})
    if num == info.get("BootCurrent"):
        # eigene, nicht benutzte Notfall-Einträge aufräumen
        for e in info["entries"]:
            if e["label"] == OWN_LABEL and e["num"] != num:
                if sh(["efibootmgr", "-q", "-b", e["num"], "-B"])[0] == 0:
                    msgs.append(f"Unbenutzten Eintrag Boot{e['num']} '{OWN_LABEL}' entfernt.")
        if msgs:
            info = efi_entries()
    esp = stick_esp()
    if not num:
        num = stick_entry(info, esp)
    if not num and create:
        if not esp or not esp.get("part"):
            return False, "EFI-Partition des Sticks nicht gefunden (läuft das System von CD/ISO-Datei?)."
        rc, o, e = sh(["efibootmgr", "-q", "-c", "-d", esp["disk"], "-p", str(esp["partn"]),
                       "-L", OWN_LABEL, "-l", r"\EFI\boot\bootx64.efi"], 30)
        if rc:
            return False, f"efibootmgr -c fehlgeschlagen: {e.strip() or o.strip()}"
        info = efi_entries()
        num = stick_entry(info, esp)
        msgs.append(f"Boot-Eintrag Boot{num} '{OWN_LABEL}' angelegt (Notlösung, da die Firmware den Stick "
                    "über einen temporären Eintrag gebootet hat; ob er funktioniert, zeigt der nächste Neustart "
                    "– sonst im Firmware-Setup USB zuerst stellen).")
    if not num:
        return False, "Kein Boot-Eintrag für den Stick gefunden."
    sh(["efibootmgr", "-q", "-b", num, "-a"])
    if info["BootOrder"][:1] != [num]:
        order = [num] + [x for x in info["BootOrder"] if x != num]
        rc, o, e = sh(["efibootmgr", "-q", "-o", ",".join(order)])
        if rc:
            return False, f"BootOrder setzen fehlgeschlagen: {e.strip()}"
        msgs.append(f"BootOrder jetzt {','.join(order)} (Stick = Boot{num} zuerst).")
    else:
        msgs.append(f"Stick (Boot{num}) steht bereits an erster Stelle der BootOrder.")
    return True, " ".join(msgs)


def schedule(cmd, delay):
    unit = f"livemcp-power-{int(time.time())}"
    return sh(["systemd-run", "--on-active", f"{delay}s", "--unit", unit,
               "/bin/sh", "-c", f"sync; {cmd}"])


# --------------------------------------------------------------------------- host / boot record

def host_key():
    vendor = readf("/sys/class/dmi/id/sys_vendor")
    product = readf("/sys/class/dmi/id/product_name")
    ident = readf("/sys/class/dmi/id/product_uuid") or readf("/sys/class/dmi/id/product_serial") \
        or readf("/sys/class/dmi/id/board_serial") or socket.gethostname()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{vendor}_{product}").strip("_")[:60] or "host"
    return f"{base}_{hashlib.sha1(ident.encode()).hexdigest()[:8]}"


def hardware_name():
    parts = [readf(f"/sys/class/dmi/id/{k}") for k in ("sys_vendor", "product_name", "product_version")]
    return " ".join(p for p in parts if p and "o be filled" not in p) or "unbekannt"


def fpdt_times():
    """Firmware-Zeiten aus der ACPI-FPDT-Tabelle (echte Hardware; unabhängig vom Bootloader)."""
    base = pathlib.Path("/sys/firmware/acpi/fpdt/boot")
    vals = {}
    for k in ("firmware_start_ns", "bootloader_load_ns", "bootloader_launch_ns",
              "exitbootservice_start_ns", "exitbootservice_end_ns"):
        v = readf(base / k)
        if v.isdigit():
            vals[k] = int(v)
    res = {}
    if "bootloader_launch_ns" in vals:
        res["fw_until_bootloader"] = round((vals["bootloader_launch_ns"] - vals.get("firmware_start_ns", 0)) / 1e9, 3)
    if "exitbootservice_start_ns" in vals and "bootloader_launch_ns" in vals:
        res["bootloader_until_kernel"] = round((vals["exitbootservice_start_ns"] - vals["bootloader_launch_ns"]) / 1e9, 3)
    return res, vals


# Zeilen von initcall_debug (Bootparameter): nur für driver_times(), sonst Rauschen
INITCALL_RE = re.compile(r"\] (calling  |initcall |probe of .* returned |(\S+ )?\S+: (calling|PM: calling) )")


def kernel_messages():
    """Vollständiges Kernel-Log dieses Boots (ungekürzt, anders als sh())."""
    try:
        return subprocess.run(["dmesg"], capture_output=True, timeout=30).stdout.decode(errors="replace").splitlines()
    except (OSError, subprocess.TimeoutExpired):
        return []


def boot_finished_s():
    """Zeitpunkt (Kernel-Uhr), an dem systemd den Boot als fertig meldete; None = noch nicht fertig."""
    v = out(["systemctl", "show", "-P", "FinishTimestampMonotonic"])
    return int(v) / 1e6 if v.isdigit() and int(v) else None


def slowest_probe():
    best = max(((int(m[3]) / 1e6, m[1], int(m[2])) for m in (
        re.search(r"\] probe of (\S+) returned (-?\d+) after (\d+) usecs", l) for l in kernel_messages()) if m), default=None)
    return {"device": best[1], "seconds": round(best[0], 3), "result": best[2]} if best else None


def driver_times(n=15, min_ms=50):
    """Dauer je Gerät (probe) und je Treiber-Initialisierung (initcall), langsamste zuerst."""
    probes, calls = [], []
    for line in kernel_messages():
        m = re.search(r"\] probe of (\S+) returned (-?\d+) after (\d+) usecs", line)
        if m:
            probes.append((int(m[3]) / 1000, m[1], int(m[2])))
            continue
        m = re.search(r"\] initcall (\S+?)\+\S+(?: \[(\S+)\])? returned (-?\d+) after (\d+) usecs", line)
        if m:
            calls.append((int(m[4]) / 1000, m[1] + (f" [{m[2]}]" if m[2] else ""), int(m[3])))
    if not probes and not calls:
        return "keine Daten (Bootparameter initcall_debug fehlt)"
    rows = ["Geräte (probe):"]
    for ms, dev, rc in sorted(probes, reverse=True)[:n]:
        if ms < min_ms:
            break
        desc = ""
        if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.\d", dev):
            desc = "  " + " ".join(out(["lspci", "-nn", "-s", dev]).split(" ")[1:])
            drv = os.path.basename(os.path.realpath(f"/sys/bus/pci/devices/{dev}/driver"))
            desc += f"  Treiber: {drv}" if drv != "driver" else "  (kein Treiber gebunden)"
        rows.append(f"{ms / 1000:9.3f}s  {dev}{f'  FEHLER {rc}' if rc else ''}{desc}")
    rows.append("Treiber/Module (initcall):")
    rows += [f"{ms / 1000:9.3f}s  {f}{f'  Rückgabe {rc}' if rc else ''}"
             for ms, f, rc in sorted(calls, reverse=True)[:n] if ms >= min_ms]
    return "\n".join(rows)


def dmesg_gaps(n=12):
    end = boot_finished_s()
    prev, gaps = None, []
    for line in kernel_messages():
        m = re.match(r"\[\s*(\d+\.\d+)\]", line)
        if not m or INITCALL_RE.search(line):
            continue
        t = float(m.group(1))
        if end and t > end:                    # nach dem Boot: Leerlauf, keine Bootverzögerung
            break
        if prev:
            gaps.append((t - prev[0], prev[1], line))
        prev = (t, line)
    gaps.sort(key=lambda g: g[0], reverse=True)
    return "\n".join(f"+{g:7.3f}s  nach: {a}\n           vor:  {b}" for g, a, b in gaps[:n])


# ---- Messreihen: BIOS-Einstellung ändern, mehrfach booten, Firmware-Zeiten vergleichen

def host_dir():
    return DATA / "hosts" / host_key()


def load_json(path):
    try:
        return json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}


def experiment_for_boot(boot_id):
    """Ordnet diesen Boot der laufenden Messreihe zu (einmal je boot_id)."""
    f = host_dir() / "experiment.json"
    exp = load_json(f)
    if not exp.get("label"):
        return None
    if boot_id == exp.get("set_in_boot"):          # Änderung gilt erst ab dem nächsten Start
        return None
    if exp.get("last_boot_id") != boot_id:
        exp["boots"] = exp.get("boots", 0) + 1
        exp["last_boot_id"] = boot_id
        f.write_text(json.dumps(exp, ensure_ascii=False))
    return {"label": exp["label"], "n": exp["boots"]}


def restart_gap():
    """Ersatz ohne FPDT: Sekunden vom Neustart-Befehl (Tool reboot) bis zum Kernelstart.
    Enthält Herunterfahren und Bootmenü, taugt also nur zum Vergleich."""
    f = host_dir() / "reboot-at"
    v = readf(f)
    try:
        f.unlink()
        gap = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME) - float(v)
    except (OSError, ValueError):
        return {}
    return {"restart_gap": round(gap, 1)} if 0 < gap < 900 else {}


def pci_devices(d):
    """Geräte eines protokollierten Boots ohne Adresse (die verschiebt sich beim Abschalten)."""
    res = []
    for line in readf(d / "lspci.txt").splitlines():
        m = re.match(r"[0-9a-f:.]+ (.+)", line)
        if m:
            res.append(m[1])
    return res


def compare_experiments(baseline=None):
    series, devs = {}, {}
    for f in sorted((host_dir() / "boots").glob("*/summary.json")):
        j = load_json(f)
        e = j.get("experiment")
        if e:
            series.setdefault(e["label"], []).append((e["n"], j.get("times", {})))
            devs[e["label"]] = pci_devices(f.parent)
    if not series:
        return "Noch keine Boots mit Messreihe protokolliert."
    base = baseline if baseline in series else next(iter(series))
    all_t = [t for v in series.values() for _, t in v]
    key = "fw_until_bootloader" if all("fw_until_bootloader" in t for t in all_t) else "restart_gap"
    rows = ["Messgröße: " + ("reine Firmware-Zeit bis zum Bootloader (ACPI FPDT)" if key == "fw_until_bootloader" else
            "Neustart-Befehl bis Kernelstart (keine durchgehenden FPDT-Daten; enthält Herunterfahren und Bootmenü)"),
            f"Vergleichsbasis: {base}", "",
            f"{'Einstellung':32} {'Starts':>6} {'Median':>8} {'min':>7} {'max':>7} {'Differenz':>10}  Bewertung"]

    def values(label):
        # Der erste Start nach einer BIOS-Änderung ist oft langsamer (Speichertraining) -> auslassen
        v = [(n, t[key]) for n, t in series[label] if key in t]
        return [x for n, x in v if n > 1] or [x for _, x in v]

    def few(label):
        return len([1 for n, t in series[label] if n > 1 and key in t]) < 2

    def median(v):
        v = sorted(v)
        return (v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2

    b = values(base)
    for label in series:
        v = values(label)
        if not v:
            rows.append(f"{label[:32]:32} {len(series[label]):>6}  keine Messwerte")
            continue
        diff = median(v) - median(b) if b else 0
        if label == base:
            verdict = "Basis" + (" – zu wenige Starts" if few(base) else "")
        elif few(label) or few(base):
            verdict = "zu wenige Starts (je mind. 3)"
        elif abs(diff) >= 0.5 and (max(v) < min(b) or min(v) > max(b)):
            verdict = "SCHNELLER" if diff < 0 else "LANGSAMER"
        else:
            verdict = "kein klarer Unterschied"
        rows.append(f"{label[:32]:32} {len(series[label]):>6} {median(v):7.2f}s {min(v):6.2f}s {max(v):6.2f}s "
                    f"{diff:+9.2f}s  {verdict}")
        if label != base:
            gone, new = list(devs[base]), []
            for x in devs[label]:
                gone.remove(x) if x in gone else new.append(x)
            rows += [f"      verschwunden: {x[:110]}" for x in gone] + [f"      neu: {x[:110]}" for x in new]
            if not gone and not new:
                rows.append("      Geräteliste (PCI) unverändert – hat die Einstellung gegriffen?")
    rows.append("\nDer jeweils erste Start nach einer Änderung zählt nicht mit, sobald weitere vorliegen.")
    return "\n".join(rows)


def record_boot():
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    d = DATA / "hosts" / host_key() / "boots" / stamp
    d.mkdir(parents=True, exist_ok=True)
    files = {
        "analyze-time.txt": ["systemd-analyze", "time"],
        "analyze-blame.txt": ["systemd-analyze", "blame", "--no-pager"],
        "analyze-critical-chain.txt": ["systemd-analyze", "critical-chain", "--no-pager"],
        "dmesg.txt": ["dmesg", "-T"],
        "journal-warnings.txt": ["journalctl", "-b", "-p", "warning", "--no-pager"],
        "efibootmgr.txt": ["efibootmgr", "-v"],
        "lspci.txt": ["lspci", "-nnk"],
        "lsusb.txt": ["lsusb", "-t"],
        "failed-units.txt": ["systemctl", "--failed", "--no-pager"],
    }
    for name, cmd in files.items():
        rc, o, e = sh(cmd, 60)
        (d / name).write_text(o + e)
    (d / "slow-drivers.txt").write_text(driver_times())
    t = (d / "analyze-time.txt").read_text()
    efi = efi_entries() if efi_available() else {"BootCurrent": None, "entries": []}
    cur = efi.get("BootCurrent")
    boot_id = readf("/proc/sys/kernel/random/boot_id")
    summary = {
        "timestamp": stamp,
        "experiment": experiment_for_boot(boot_id),
        "boot_id": readf("/proc/sys/kernel/random/boot_id"),
        "host": host_key(),
        "hardware": hardware_name(),
        "bios": f"{readf('/sys/class/dmi/id/bios_vendor')} {readf('/sys/class/dmi/id/bios_version')} ({readf('/sys/class/dmi/id/bios_date')})",
        "kernel": os.uname().release,
        "uefi": efi_available(),
        "secure_boot": secure_boot_state(),
        "boot_current": cur,
        "boot_current_label": next((e["label"] for e in efi["entries"] if e["num"] == cur), None),
        "times": {**parse_startup(t), **fpdt_times()[0], **restart_gap()},
        "analyze_time": t.strip(),
        "slowest_device": slowest_probe(),
        "failed_units": len([l for l in (d / "failed-units.txt").read_text().splitlines() if "failed" in l and "●" in l]),
        "kernel_errors": len(sh(["dmesg", "--level=emerg,alert,crit,err"])[1].splitlines()),
    }
    (d / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    return d, summary


# --------------------------------------------------------------------------- Plattenschutz
#
# Standard bei jedem Start: alle Datenträger außer dem Stick sind im Kernel schreibgeschützt
# (blockdev --setro, schon in der Initramfs und per udev für neue Geräte), und Befehle der KI
# laufen in einer systemd-Sandbox ohne Rechte, diesen Schutz aufzuheben. Freigeben lässt sich
# das nur physisch an der Konsole (Taste F) – es gibt bewusst kein MCP-Tool dafür.

PROT_FILE = RUN / "protection"                         # "protected" | "unlocked"
PROT_PERSIST = DATA / "protection-unlocked-persistent"  # enthält Machine-ID -> dort auch nach Neustart frei

SANDBOX_DROP_CAPS = ("CAP_SYS_ADMIN CAP_SYS_RAWIO CAP_SYS_MODULE CAP_SYS_PTRACE CAP_SYS_BOOT "
                     "CAP_LINUX_IMMUTABLE CAP_MKNOD CAP_BPF CAP_SETFCAP CAP_MAC_ADMIN CAP_MAC_OVERRIDE")


def protected():
    return readf(PROT_FILE) != "unlocked"


def protection_persistent():
    """Dauerhafte Freigabe gilt nur für den Rechner, an dem sie erteilt wurde (Machine-ID aus der
    DMI-UUID). Steckt der Stick an einem anderen Rechner, startet er dort geschützt."""
    mid = readf("/etc/machine-id").strip()
    return bool(mid) and readf(PROT_PERSIST).strip() == mid


def local_disks():
    """Alle Datenträger außer Stick, Loop, CD, zram – mit Kindern (Partitionen, LVM, LUKS)."""
    stick = live_medium()[0]
    res = []
    for d in lsblk_json(cols="NAME,TYPE,SIZE,MODEL,TRAN,RO,MOUNTPOINTS,FSTYPE,LABEL"):
        n = d.get("name", "")
        if d.get("type") != "disk" or n == stick or re.match(r"/dev/(loop|sr|zram|ram)", n):
            continue
        res.append(d)
    return res


def _all_nodes(disks):
    return [x for x in flatten(disks)]


def disk_users(nodes):
    """Prozesse mit offenen Handles auf diese Geräte: {basename: ['comm[pid] lesend', ...]}"""
    names = {os.path.basename(n) for n in nodes}
    for n in list(nodes):                                    # /dev/mapper/x -> dm-N
        try:
            names.add(os.path.basename(os.path.realpath(n)))
        except OSError:
            pass
    users = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                t = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if not t.startswith("/dev/") or os.path.basename(t) not in names:
                continue
            try:
                flags = int(re.search(r"flags:\s*(\d+)", readf(f"/proc/{pid}/fdinfo/{fd}")).group(1), 8)
            except (AttributeError, ValueError):
                flags = 0
            mode = "SCHREIBEND" if flags & 3 else "lesend"
            users.setdefault(os.path.basename(t), set()).add(f"{readf(f'/proc/{pid}/comm')}[{pid}] {mode}")
    return users


def mount_options():
    res = {}
    for line in out(["findmnt", "-rno", "SOURCE,TARGET,OPTIONS"]).splitlines():
        p = line.split(" ")
        if len(p) >= 3:
            res.setdefault(p[0], []).append((p[1].replace("\\x20", " "), "rw" in p[2].split(",")))
    return res


def disk_report():
    """Strukturierter Zustand aller lokalen Datenträger für Konsole und MCP."""
    disks = local_disks()
    nodes = _all_nodes(disks)
    mounts = mount_options()
    users = disk_users([n["name"] for n in nodes])
    rows = []
    for d in disks:
        for n in flatten([d]):
            depth = 0
            q = n
            while q.get("_parent"):
                depth += 1
                q = q["_parent"]
            name = n["name"]
            base = os.path.basename(os.path.realpath(name)) if os.path.exists(name) else os.path.basename(name)
            rows.append({
                "name": name, "depth": depth, "type": n.get("type"), "size": n.get("size") or "",
                "model": (n.get("model") or "").strip(), "fstype": n.get("fstype") or "",
                "ro": bool(n.get("ro")), "mounts": mounts.get(name, []),
                "users": sorted(users.get(os.path.basename(name), set()) | users.get(base, set())),
            })
    return rows


def disk_report_text():
    st = "GESCHÜTZT (nur Lesen)" if protected() else (
        "FREIGEGEBEN – SCHREIBZUGRIFF MÖGLICH" + (" (dauerhaft, auch nach Neustart)" if protection_persistent() else " (bis zum Neustart)"))
    lines = [f"Lokale Datenträger: {st}"]
    rows = disk_report()
    if not rows:
        lines.append("  (keine lokalen Datenträger gefunden)")
    for r in rows:
        ind = "  " * (r["depth"] + 1)
        lines.append(f"{ind}{r['name']} {r['size']} {r['type']} {r['fstype']} {r['model']}  "
                     f"{'schreibgeschützt' if r['ro'] else 'BESCHREIBBAR'}")
        for mp, rw in r["mounts"]:
            lines.append(f"{ind}  gemountet: {mp} ({'SCHREIBEND' if rw else 'nur lesend'})")
        for u in r["users"]:
            lines.append(f"{ind}  Zugriff: {u}")
    return "\n".join(lines)


def _set_ro(nodes, ro):
    errs = []
    order = nodes if ro else nodes                     # Kernel prüft Disk- und Partitions-Flag
    for n in order:
        rc, o, e = sh(["blockdev", "--setro" if ro else "--setrw", n], 15)
        if rc:
            errs.append(f"{n}: {e.strip()}")
    return errs


def protect_disks():
    """Schutz aktivieren: schreibende Mounts auf ro umstellen, Kernel-Schreibschutz setzen."""
    RUN.mkdir(parents=True, exist_ok=True)
    PROT_FILE.write_text("protected\n")
    try:
        PROT_PERSIST.unlink()
    except OSError:
        pass
    msgs = []
    rows = disk_report()
    for r in rows:
        for mp, rw in r["mounts"]:
            if rw:
                sh(["sync"], 60)
                rc, o, e = sh(["mount", "-o", "remount,ro", mp], 60)
                msgs.append(f"{mp}: auf nur-lesend umgestellt" if rc == 0 else
                            f"{mp}: Umstellen auf nur-lesend FEHLGESCHLAGEN ({e.strip()}) – bitte aushängen!")
    errs = _set_ro([r["name"] for r in rows], True)
    msgs += [f"Schreibschutz fehlgeschlagen: {x}" for x in errs]
    msgs.append(f"Schreibschutz aktiv für {len(rows)} Geräte.")
    log_activity("KONSOLE: Plattenschutz aktiviert")
    return msgs


def unlock_disks(persistent=False):
    RUN.mkdir(parents=True, exist_ok=True)
    PROT_FILE.write_text("unlocked\n")                 # zuerst, damit udev nicht wieder schützt
    if persistent:
        PROT_PERSIST.parent.mkdir(parents=True, exist_ok=True)
        PROT_PERSIST.write_text(readf("/etc/machine-id").strip() + "\n")
    rows = disk_report()
    errs = _set_ro([r["name"] for r in rows], False)
    log_activity("KONSOLE: lokale Platten FREIGEGEBEN" + (" (dauerhaft)" if persistent else ""))
    return [f"Freigegeben: {len(rows)} Geräte" + (" – dauerhaft" if persistent else " – bis zum Neustart")] + \
           [f"Fehler: {x}" for x in errs]


def boot_protection():
    """Beim Start (prepare.sh): gespeicherte Wahl anwenden, Standard = geschützt."""
    if protection_persistent():
        return unlock_disks(persistent=True)
    return protect_disks()


def sandbox_props(timeout=None):
    props = ["ProtectSystem=strict",
             "ReadWritePaths=-/tmp -/var/tmp -/root -/data/livemcp/jobs -/data/livemcp/work",
             f"CapabilityBoundingSet=~{SANDBOX_DROP_CAPS}",
             "NoNewPrivileges=yes", "ProtectKernelModules=yes",
             # /sys, cgroups, EFI-NVRAM, /proc/sys nur lesbar. Bewusst NICHT ProtectKernelTunables/
             # ProtectControlGroups: die legen unter systemd 257 ein beschreibbares /sys darüber.
             "ReadOnlyPaths=/sys /proc/sys -/proc/sysrq-trigger -/sys/firmware/efi/efivars -/sys/fs/cgroup",
             "ProtectClock=yes", "ProtectHostname=yes", "RestrictNamespaces=yes", "LockPersonality=yes",
             "InaccessiblePaths=-/run/systemd/private -/run/systemd/io.systemd.sysext -/run/dbus "
             "-/run/udev/control -/run/livemcp",  # nicht ganz /run/systemd: dort liegen systemds Sperrknoten
             "DevicePolicy=closed", "DeviceAllow=/dev/kmsg r", "DeviceAllow=char-cpu/msr r",
             "DeviceAllow=char-cpu/cpuid r", "DeviceAllow=/dev/rtc0 r",
             "Environment=HOME=/root LANG=C.UTF-8 TERM=dumb", "WorkingDirectory=/root"]
    blk = readf("/proc/devices").split("Block devices:")[-1]
    for name in sorted({l.split()[1] for l in blk.splitlines() if len(l.split()) == 2}):
        props.append(f"DeviceAllow=block-{name} r")
    if timeout:
        props.append(f"RuntimeMaxSec={int(timeout) + 5}")
    args = []
    for p in props:
        args += ["-p", p]
    return args


def run_guarded(command, timeout, stdin=None):
    """Bash-Befehl der KI ausführen: im Schutzmodus in der Sandbox, sonst direkt als root."""
    if not protected():
        return sh(command, timeout, stdin)
    cmd = ["systemd-run", "--quiet", "--collect", "--pipe", "--wait", "--service-type=exec",
           *sandbox_props(timeout), "/bin/bash", "-c", command]
    return sh(cmd, timeout + 10, stdin if stdin is not None else "")


PROTECTED_HINT = ("Die lokalen Datenträger sind GESCHÜTZT (Kernel-Schreibschutz, KI-Befehle in Sandbox). "
                  "Schreibzugriff kann nur der Nutzer direkt an der Konsole des Rechners freigeben "
                  "(Taste F, Bestätigung durch Eintippen). Bitte den Nutzer fragen; es gibt kein Tool dafür.")


# --------------------------------------------------------------------------- tools

TOOLS, HANDLERS = [], {}


def tool(name, description, props=None, required=(), readonly=False, destructive=False):
    def deco(fn):
        TOOLS.append({
            "name": name, "description": description,
            "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)},
            "annotations": {"readOnlyHint": readonly, "destructiveHint": destructive},
        })
        HANDLERS[name] = fn
        return fn
    return deco


S = lambda d: {"type": "string", "description": d}
I = lambda d: {"type": "integer", "description": d}
B = lambda d: {"type": "boolean", "description": d}


@tool("run_command",
      "Führt einen Bash-Befehl als root auf dem Live-System aus (dmesg, journalctl, lspci, smartctl, "
      "efibootmgr, ...). Liefert Exit-Code, stdout und stderr. Im Schutzmodus (Standard) läuft der "
      "Befehl in einer Sandbox: System nur lesbar (schreibbar: /tmp, /root, /data/livemcp/work), "
      "Datenträger nur lesend, /sys und EFI-Variablen nur lesend (Bootreihenfolge über efi_set_boot), "
      "kein mount/systemctl/Modulladen/rdmsr. Für Befehle > 10 Minuten start_job.",
      {"command": S("Bash-Befehl"), "timeout_s": I("Timeout in Sekunden (Standard 120, max 900)"),
       "stdin": S("Optionaler Text für stdin")}, ["command"], destructive=True)
def t_run_command(a):
    timeout = max(1, min(int(a.get("timeout_s") or 120), 900))
    rc, o, e = run_guarded(a["command"], timeout, a.get("stdin"))
    text = f"exit code: {rc}{'  [Sandbox: Plattenschutz aktiv]' if protected() else '  [OHNE Schutz]'}\n--- stdout ---\n{o}"
    if e:
        text += f"\n--- stderr ---\n{e}"
    return text, rc != 0


@tool("start_job",
      "Startet einen lang laufenden Befehl im Hintergrund (z.B. memtester, stress-ng, fio auf /tmp). "
      "Ausgabe in /data/livemcp/jobs/<id>.log (persistent). Gleiche Sandbox-Regeln wie run_command.",
      {"command": S("Bash-Befehl"), "name": S("Kurzname (optional)")}, ["command"], destructive=True)
def t_start_job(a):
    jobs = DATA / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    (DATA / "work").mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", a.get("name") or "job")[:30]
    jid = f"{time.strftime('%Y%m%d-%H%M%S')}-{name}"
    log, rcf = jobs / f"{jid}.log", jobs / f"{jid}.rc"
    (jobs / f"{jid}.cmd").write_text(a["command"] + "\n")
    cmd = ["systemd-run", "--quiet", "--collect", "--unit", f"livemcp-job-{jid}",
           "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}"]
    if protected():
        cmd += sandbox_props()
    cmd += ["/bin/bash", "-c", 'bash -c "$1"; echo $? >"$2"', "_", a["command"], str(rcf)]
    rc, o, e = sh(cmd, 30)
    if rc:
        return f"Start fehlgeschlagen: {e.strip()}", True
    return f"Job gestartet: {jid} ({'Sandbox' if protected() else 'OHNE Schutz'})\nLog: {log}"


def _job_running(jid):
    st = out(["systemctl", "is-active", f"livemcp-job-{jid}.service"])
    return st in ("active", "activating") and not (DATA / "jobs" / f"{jid}.rc").exists()


@tool("job_status",
      "Status und Ausgabe-Ende eines Hintergrundjobs. Ohne job_id: Liste aller Jobs.",
      {"job_id": S("Job-ID von start_job"), "tail_lines": I("Anzahl Logzeilen (Standard 60)")},
      readonly=True)
def t_job_status(a):
    jobs = DATA / "jobs"
    if not a.get("job_id"):
        if not jobs.exists():
            return "Keine Jobs."
        rows = []
        for c in sorted(jobs.glob("*.cmd")):
            jid = c.stem
            rc = readf(jobs / f"{jid}.rc")
            state = "läuft" if _job_running(jid) else (f"beendet, exit {rc}" if rc else "abgebrochen/unbekannt")
            rows.append(f"{jid:40} {state:22} {c.read_text().strip()[:80]}")
        return "\n".join(rows) or "Keine Jobs."
    jid = a["job_id"]
    log = jobs / f"{jid}.log"
    if not log.exists():
        return f"Job {jid} nicht gefunden.", True
    n = int(a.get("tail_lines") or 60)
    lines = log.read_text(errors="replace").splitlines()
    rc = readf(jobs / f"{jid}.rc")
    state = "läuft" if _job_running(jid) else (f"beendet, exit {rc}" if rc else "abgebrochen/unbekannt")
    return f"Job {jid}: {state}\nBefehl: {readf(jobs / f'{jid}.cmd')}\n--- letzte {n} von {len(lines)} Zeilen ---\n" + "\n".join(lines[-n:])


@tool("stop_job", "Beendet einen Hintergrundjob.", {"job_id": S("Job-ID")}, ["job_id"], destructive=True)
def t_stop_job(a):
    jid = re.sub(r"[^A-Za-z0-9_-]+", "", a["job_id"])
    rc, o, e = sh(["systemctl", "stop", f"livemcp-job-{jid}.service"], 60)
    return (f"Job {jid} beendet." if rc == 0 else f"Stoppen fehlgeschlagen: {e.strip()}"), rc != 0


@tool("read_file", "Liest eine Datei (Text). Große Dateien mit offset/max_bytes stückweise lesen.",
      {"path": S("Absoluter Pfad"), "offset": I("Byte-Offset (Standard 0)"),
       "max_bytes": I("Maximale Bytes (Standard 100000)")}, ["path"], readonly=True)
def t_read_file(a):
    p = pathlib.Path(a["path"])
    off, n = int(a.get("offset") or 0), min(int(a.get("max_bytes") or 100_000), MAX_OUT)
    with open(p, "rb") as f:
        f.seek(off)
        data = f.read(n)
    size = p.stat().st_size if p.is_file() and p.stat().st_size else None
    if b"\0" in data[:4096]:
        chunk = data[:2048]
        rows = [f"{off + i:08x}  {chunk[i:i + 16].hex(' ')}" for i in range(0, len(chunk), 16)]
        return f"[Binärdaten – Hexdump der ersten {len(chunk)} Bytes]\n" + "\n".join(rows)
    info = f"[{p} – Bytes {off}-{off + len(data)}" + (f" von {size}]" if size is not None else "]")
    return info + "\n" + data.decode("utf-8", "replace")


@tool("write_file", "Schreibt (oder ergänzt) eine Textdatei. Im Schutzmodus nur in /tmp, /root, "
      "/data/livemcp/work.",
      {"path": S("Absoluter Pfad"), "content": S("Inhalt"), "append": B("anhängen statt überschreiben"),
       "mode": S("Optionale Rechte, oktal, z.B. 0755")}, ["path", "content"], destructive=True)
def t_write_file(a):
    script = ('mkdir -p "$(dirname "$1")" && if [ "$2" = a ]; then cat >>"$1"; else cat >"$1"; fi '
              '&& { [ -z "$3" ] || chmod "$3" "$1"; }')
    mode = re.sub(r"[^0-7]", "", str(a.get("mode") or ""))
    cmd = "bash -c " + shlex.quote(script) + " _ " + " ".join(
        shlex.quote(x) for x in (a["path"], "a" if a.get("append") else "w", mode))
    rc, o, e = run_guarded(cmd, 60, a["content"])
    if rc:
        return f"Schreiben fehlgeschlagen: {e.strip()}" + (f"\n{PROTECTED_HINT}" if protected() else ""), True
    return f"{len(a['content'])} Zeichen nach {a['path']} geschrieben."


@tool("disk_protection",
      "Zeigt den Schutzstatus der lokalen Datenträger: geschützt/freigegeben, Kernel-Schreibschutz je Gerät, "
      "Mounts (ro/rw) und Prozesse mit Zugriff. Ändern kann den Status nur der Nutzer an der Konsole.",
      readonly=True)
def t_disk_protection(a):
    return disk_report_text() + ("\n\n" + PROTECTED_HINT if protected() else
                                 "\n\nACHTUNG: Schreibzugriffe auf lokale Datenträger sind möglich und nicht rückgängig zu machen.")


@tool("system_overview",
      "Überblick über die Hardware: DMI/BIOS, CPU, RAM, Datenträger, PCI/USB-Geräte mit Treibern, "
      "Netzwerk, Firmware-Modus, Secure Boot, Kernel.", readonly=True)
def t_system_overview(a):
    parts = [
        f"### Kurzfassung\nHardware: {hardware_name()}\nHost-Key: {host_key()}\nKernel: {os.uname().release}\n"
        f"UEFI: {'ja' if efi_available() else 'nein (Legacy/CSM)'} · Secure Boot: {secure_boot_state()}\n"
        f"Datenpartition persistent: {'ja' if is_persistent() else 'nein'}\n",
        section("DMI (System/BIOS/Board)", "dmidecode -t system -t bios -t baseboard | grep -vE '^\\s*$|^#|Handle'"),
        section("CPU", "lscpu"),
        section("Speicher", "free -h; echo; dmidecode -t memory | grep -E 'Size|Type:|Speed|Manufacturer|Part Number|Locator' | grep -v 'No Module' | paste - - - - - - - 2>/dev/null | head -32"),
        section("Datenträger", ["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,LABEL,MODEL,TRAN,RM,MOUNTPOINTS"]),
        section("PCI (mit Treibern)", ["lspci", "-nnk"]),
        section("USB", ["lsusb"]),
        section("Netzwerk", "ip -br link; ip -br addr"),
        section("Kernel-Kommandozeile", ["cat", "/proc/cmdline"]),
    ]
    return "\n".join(parts)


@tool("hardware_health",
      "Gesundheitscheck: SMART/NVMe-Status aller Datenträger, Sensoren/Temperaturen, Akku, "
      "Speicher-/MCE-Fehler (EDAC, rasdaemon), Kernel-Fehler, Firmware-Ladefehler, Thermal-Throttling.",
      readonly=True)
def t_hardware_health(a):
    parts = [section("Sensoren", "sensors 2>&1 || true")]
    for d in lsblk_json(cols="NAME,TYPE,TRAN"):
        if d.get("type") != "disk" or d["name"].startswith(("/dev/loop", "/dev/zram", "/dev/sr")):
            continue
        if "nvme" in d["name"]:
            parts.append(section(f"NVMe {d['name']}", f"nvme smart-log {d['name']}; smartctl -H -i {d['name']}", 60))
        else:
            parts.append(section(f"SMART {d['name']}", f"smartctl -H -i -A {d['name']}", 60))
    parts += [
        section("Akku", "for b in /sys/class/power_supply/*; do echo \"== $b\"; grep -H . $b/{type,status,capacity,energy_full,energy_full_design,charge_full,charge_full_design,cycle_count} 2>/dev/null; done"),
        section("EDAC / RAS", "edac-util -v 2>&1; ras-mc-ctl --summary 2>&1; ras-mc-ctl --errors 2>&1 | tail -40"),
        section("Kernel-Fehler (err und schlimmer)", "dmesg -T --level=emerg,alert,crit,err"),
        section("Firmware-/Treiber-Probleme", "dmesg -T | grep -iE 'firmware|failed|timeout|timed out|error|mce|hardware error|i/o error|reset|throttl|ACPI (BIOS )?(Error|Warning)' | tail -120"),
        section("Thermal Throttling", "grep -H . /sys/devices/system/cpu/cpu*/thermal_throttle/*count 2>/dev/null | head -40"),
        section("Fehlgeschlagene Units", ["systemctl", "--failed", "--no-pager"]),
    ]
    return "\n".join(parts)


@tool("kernel_log", "Kernel-Log (dmesg) des laufenden Live-Systems, optional gefiltert.",
      {"level": S("'err', 'warn' oder 'all' (Standard all)"), "grep": S("Optionaler Regex-Filter (grep -iE)")},
      readonly=True)
def t_kernel_log(a):
    lvl = {"err": "--level=emerg,alert,crit,err", "warn": "--level=emerg,alert,crit,err,warn"}.get(a.get("level") or "all", "")
    cmd = f"dmesg -T {lvl}"
    if not a.get("grep"):                      # initcall_debug-Zeilen siehe boot_analysis
        cmd += " | grep -vE '\\] (calling  |initcall |probe of .* returned )'"
    if a.get("grep"):
        cmd += " | grep -iE -- " + shlex.quote(a["grep"])
    return sh(cmd, 30)[1] or "(keine Treffer)"


@tool("boot_analysis",
      "Analyse des aktuellen Boots (Stick): systemd-analyze time (Firmware/Loader/Kernel/Userspace), "
      "blame, critical-chain, Dauer je Gerät/Treiber (findet hängende Controller), die größten "
      "Zeitlücken im Kernel-Log, UEFI-Infos.", readonly=True)
def t_boot_analysis(a):
    state = out(["systemctl", "is-system-running"])
    parts = [
        f"System-Status: {state}\n",
        section("systemd-analyze time", ["systemd-analyze", "time"]),
        "### Firmware-Zeiten (ACPI FPDT)\n" + (json.dumps(fpdt_times(), indent=1) if fpdt_times()[1] else
            "nicht verfügbar (Firmware liefert keine FPDT-Tabelle)") + "\n",
        section("blame (Top 30)", "systemd-analyze blame --no-pager | head -30"),
        section("critical-chain", ["systemd-analyze", "critical-chain", "--no-pager"]),
        f"### Langsamste Geräte und Treiber (Kernel)\n{driver_times()}\n",
        f"### Größte Lücken im Kernel-Log bis Boot-Ende (Hinweis auf langsame Treiber/Timeouts)\n{dmesg_gaps()}\n",
        section("BIOS", "dmidecode -t bios | grep -E 'Vendor|Version|Release Date|BIOS Revision|Firmware Revision'"),
        section("UEFI Boot-Einträge", ["efibootmgr", "-v"]),
    ]
    return "\n".join(parts)


@tool("boot_history",
      "Zeigt die auf dem Stick gespeicherten Boot-Protokolle (pro Rechner): Zeitpunkte und "
      "Firmware/Loader/Kernel/Userspace-Zeiten. Die Rohdaten liegen in /data/livemcp/hosts/<host>/boots/.",
      {"all_hosts": B("alle Rechner statt nur diesem"), "limit": I("max. Einträge (Standard 30)")},
      readonly=True)
def t_boot_history(a):
    base = DATA / "hosts"
    hosts = sorted(base.glob("*")) if a.get("all_hosts") else [base / host_key()]
    rows = [f"Persistent: {'ja' if is_persistent() else 'NEIN (nur RAM – Datenpartition fehlt)'}"]
    for h in hosts:
        boots = sorted((h / "boots").glob("*/summary.json"))[-int(a.get("limit") or 30):]
        rows.append(f"\n## {h.name}  ({len(boots)} Boots)")
        rows.append(f"{'Zeit':16} {'firmware':>9} {'loader':>8} {'kernel':>8} {'initrd':>8} {'userspace':>9} {'gesamt':>8}  Fehler  Boot-Eintrag")
        for s in boots:
            j = json.loads(s.read_text())
            t = j.get("times", {})
            f = lambda k: f"{t[k]:.1f}s" if k in t else "-"
            rows.append(f"{j['timestamp']:16} {f('firmware'):>9} {f('loader'):>8} {f('kernel'):>8} {f('initrd'):>8} "
                        f"{f('userspace'):>9} {f('total'):>8}  {j.get('kernel_errors', '?'):>6}  "
                        f"{j.get('boot_current') or '-'} {j.get('boot_current_label') or ''}")
            sd = j.get("slowest_device")
            if sd and sd["seconds"] >= 1:
                rows.append(f"{'':16} -> langsamstes Gerät: {sd['device']} {sd['seconds']:.1f}s"
                            + (f" FEHLER {sd['result']}" if sd["result"] else ""))
    return "\n".join(rows)


@tool("boot_experiment",
      "Messreihe für langsame Firmware/Hardware per Ausschlussverfahren: eine BIOS-Einstellung ändern, "
      "mehrfach booten, Zeiten vergleichen. action=start: alle Boots ab dem nächsten Start bekommen das "
      "Etikett 'label' (z.B. 'Ausgangszustand', 'Thunderbolt aus'). action=compare: Vergleichstabelle mit "
      "Median, Streuung, Bewertung und weggefallenen Geräten. action=stop: Messreihe beenden. Ablauf: start -> "
      "reboot(firmware_setup), Nutzer ändert GENAU EINE Einstellung -> reboot(stick), bis mind. 3 Starts -> compare.",
      {"action": {"type": "string", "enum": ["start", "compare", "stop"]}, "label": S("Bei start: was ist geändert?"),
       "baseline": S("Bei compare: Etikett der Vergleichsbasis (Standard: die erste Messreihe)")}, ["action"])
def t_boot_experiment(a):
    f = host_dir() / "experiment.json"
    if a["action"] == "compare":
        return compare_experiments(a.get("baseline"))
    if a["action"] == "stop":
        if f.exists():
            f.unlink()
        return "Messreihe beendet. Protokolle bleiben erhalten.\n\n" + compare_experiments()
    label = " ".join((a.get("label") or "").split())[:60]
    if not label:
        return "label fehlt.", True
    n = 0                                          # gleiches Etikett wieder aufnehmen: weiterzählen
    for g in (host_dir() / "boots").glob("*/summary.json"):
        e = load_json(g).get("experiment") or {}
        n = max(n, e["n"] if e.get("label") == label else 0)
    host_dir().mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"label": label, "boots": n,
                             "set_in_boot": readf("/proc/sys/kernel/random/boot_id")}, ensure_ascii=False))
    return (f"Messreihe '{label}' gilt ab dem nächsten Start (bisher {n} Starts)."
            + ("" if is_persistent() else "\nACHTUNG: keine Datenpartition – die Messreihe geht beim Neustart verloren!"))


@tool("efi_boot_info",
      "UEFI-Bootkonfiguration: alle Einträge (efibootmgr -v), BootOrder, BootNext, BootCurrent, "
      "welcher Eintrag der Stick ist, Secure-Boot-Status.", readonly=True)
def t_efi_boot_info(a):
    if not efi_available():
        return "Das System wurde nicht per UEFI gebootet – keine NVRAM-Bootvariablen verfügbar."
    info, esp = efi_entries(), stick_esp()
    num = stick_entry(info, esp)
    lines = [f"Secure Boot: {secure_boot_state()}", f"Stick-ESP: {esp}",
             f"Stick-Eintrag: {('Boot' + num) if num else 'keiner (wird bei Bedarf angelegt)'}",
             f"BootCurrent: {info['BootCurrent']}  BootNext: {info['BootNext']}  BootOrder: {','.join(info['BootOrder'])}",
             "", "Einträge:"]
    for e in info["entries"]:
        tag = " <- STICK" if e["num"] == num else (" <- aktuell gebootet" if e["num"] == info["BootCurrent"] else "")
        lines.append(f"  Boot{e['num']} {'*' if e['active'] else ' '} {e['label']}{tag}\n      {e['path']}")
    lines += ["", "--- efibootmgr -v ---", info["raw"]]
    return "\n".join(lines)


@tool("efi_set_boot",
      "Ändert UEFI-Bootvariablen. make_stick_first legt bei Bedarf einen Eintrag für den Stick an und "
      "setzt ihn an Position 1. boot_next = einmaliger Boot eines Eintrags beim nächsten Neustart.",
      {"make_stick_first": B("Stick an erste Stelle der BootOrder"),
       "boot_order": {"type": "array", "items": {"type": "string"}, "description": "Komplette neue BootOrder, z.B. ['0003','0001']"},
       "boot_next": S("Eintrag für den nächsten Boot, z.B. '0001'"),
       "clear_boot_next": B("BootNext löschen"),
       "timeout_s": I("Firmware-Boot-Menü-Timeout setzen")}, destructive=True)
def t_efi_set_boot(a):
    if not efi_available():
        return "Kein UEFI-Boot – nicht möglich.", True
    msgs, err = [], False
    if a.get("make_stick_first"):
        ok, m = ensure_stick_first()
        msgs.append(m); err |= not ok
    if a.get("boot_order"):
        order = ",".join(hexnum(x) for x in a["boot_order"])
        rc, o, e = sh(["efibootmgr", "-q", "-o", order])
        msgs.append(f"BootOrder {order}: {'ok' if rc == 0 else e.strip()}"); err |= rc != 0
    if a.get("clear_boot_next"):
        rc, o, e = sh(["efibootmgr", "-q", "-N"])
        msgs.append("BootNext gelöscht." if rc == 0 else f"BootNext löschen: {e.strip()}")
    if a.get("boot_next"):
        n = hexnum(a["boot_next"])
        rc, o, e = sh(["efibootmgr", "-q", "-n", n])
        msgs.append(f"BootNext {n}: {'ok' if rc == 0 else e.strip()}"); err |= rc != 0
    if a.get("timeout_s") is not None:
        rc, o, e = sh(["efibootmgr", "-q", "-t", str(int(a["timeout_s"]))])
        msgs.append(f"Timeout: {'ok' if rc == 0 else e.strip()}")
    info = efi_entries()
    msgs.append(f"Jetzt: BootOrder={','.join(info['BootOrder'])} BootNext={info['BootNext']}")
    return "\n".join(msgs), err


@tool("reboot",
      "Startet neu oder schaltet aus (verzögert, damit die Antwort noch ankommt). target: "
      "'stick' (Standard: Stick zuerst, BootNext gelöscht), 'entry' (einmalig den UEFI-Eintrag "
      "'entry' booten, danach wieder Stick), 'firmware_setup' (ins BIOS/UEFI-Setup), 'poweroff'. "
      "Die MCP-Verbindung bricht ab; danach warten und erneut verbinden.",
      {"target": {"type": "string", "enum": ["stick", "entry", "firmware_setup", "poweroff"]},
       "entry": S("Bei target=entry: Boot-Nummer, z.B. '0001'"),
       "delay_s": I("Verzögerung in Sekunden (Standard 5)")}, destructive=True)
def t_reboot(a):
    target = a.get("target") or "stick"
    delay = max(2, min(int(a.get("delay_s") or 5), 600))
    msgs = []
    if target in ("stick", "entry") and efi_available():
        ok, m = ensure_stick_first()
        msgs.append(m)
        if target == "stick":
            sh(["efibootmgr", "-q", "-N"])
    if target == "entry":
        if not efi_available():
            return "target=entry braucht UEFI.", True
        n = hexnum(a.get("entry") or "")
        rc, o, e = sh(["efibootmgr", "-q", "-n", n])
        if rc:
            return f"BootNext={n} fehlgeschlagen: {e.strip()}", True
        msgs.append(f"BootNext={n} gesetzt (einmalig), danach greift wieder die BootOrder.")
    cmd = {"stick": "systemctl reboot", "entry": "systemctl reboot",
           "firmware_setup": "systemctl reboot --firmware-setup", "poweroff": "systemctl poweroff"}[target]
    if target == "stick":                          # für restart_gap(); nur ohne Aufenthalt im BIOS sinnvoll
        host_dir().mkdir(parents=True, exist_ok=True)
        (host_dir() / "reboot-at").write_text(str(time.time() + delay))
    rc, o, e = schedule(cmd, delay)
    if rc:
        return f"Planen fehlgeschlagen: {e}", True
    msgs.append(f"'{cmd}' in {delay}s geplant.")
    return "\n".join(msgs)


@tool("network_status", "Netzwerkstatus: Interfaces, Adressen, Routen, DNS, WLAN-Netze, Erreichbarkeit.",
      readonly=True)
def t_network_status(a):
    return "\n".join([
        section("Adressen", "ip -br addr; echo; ip route"),
        section("NetworkManager", "nmcli general; nmcli -f DEVICE,TYPE,STATE,CONNECTION dev"),
        section("WLAN-Netze", "nmcli -f IN-USE,SSID,CHAN,SIGNAL,SECURITY dev wifi list --rescan no 2>&1 | head -30"),
        section("DNS", "resolvectl status 2>/dev/null | head -30 || cat /etc/resolv.conf"),
        section("Erreichbarkeit", "gw=$(ip route | awk '/^default/{print $3; exit}'); [ -n \"$gw\" ] && ping -c2 -W2 $gw; ping -c2 -W2 1.1.1.1; getent hosts deb.debian.org", 30),
    ])


def _probe_root(path):
    p = pathlib.Path(path)
    osr = readf(p / "etc/os-release") or readf(p / "usr/lib/os-release")
    if osr:
        m = re.search(r'^PRETTY_NAME="?([^"\n]*)', osr, re.M)
        return f"Linux: {m.group(1) if m else 'unbekannt'}"
    if (p / "Windows/System32").exists():
        return "Windows"
    if (p / "EFI").is_dir():
        return "ESP: " + ", ".join(sorted(x.name for x in (p / "EFI").iterdir()))
    return ""


def _mount(dev, mp, rw=False, subvol=None, fstype=None):
    mp = pathlib.Path(mp)
    mp.mkdir(parents=True, exist_ok=True)
    opts = ["rw" if rw else "ro"]
    if not rw:
        opts.append({"ext4": "noload", "ext3": "noload", "xfs": "norecovery",
                     "btrfs": "rescue=nologreplay"}.get(fstype, ""))
    if subvol:
        opts.append(f"subvol={subvol}")
    cmd = ["mount", "-o", ",".join(o for o in opts if o)]
    if fstype == "ntfs":
        cmd += ["-t", "ntfs3"]
    rc, o, e = sh(cmd + [dev, str(mp)], 60)
    if rc and fstype == "ntfs":
        rc, o, e = sh(["ntfs-3g", "-o", "ro" if not rw else "rw", dev, str(mp)], 60)
    return rc, e.strip()


@tool("installed_systems",
      "Findet und mountet installierte Systeme auf internen Datenträgern. action=detect: alle Partitionen "
      "mit Dateisystem und erkanntem OS (aktiviert LVM). action=mount: mountet device unter "
      "/mnt/livemcp/<name> (Standard nur lesend, ohne Journal-Replay; rw=true für Schreibzugriff, "
      "btrfs-subvol optional). action=unmount: hängt mountpoint/device wieder aus. action=luks_open: "
      "LUKS-Container mit passphrase öffnen (im Schutzmodus nur lesend) -> /dev/mapper/livemcp-<name>.",
      {"action": {"type": "string", "enum": ["detect", "mount", "unmount", "luks_open"]},
       "passphrase": S("Für luks_open"),
       "device": S("z.B. /dev/nvme0n1p2 oder /dev/mapper/vg-root"),
       "rw": B("schreibbar mounten"), "subvol": S("btrfs-Subvolume, z.B. @ oder root")},
      ["action"], destructive=True)
def t_installed_systems(a):
    action = a["action"]
    if action == "detect":
        sh("vgchange -ay 2>/dev/null; udevadm settle", 60)
        live_disk, _ = live_medium()
        rows = []
        for d in flatten(lsblk_json()):
            fs = d.get("fstype")
            if not fs or d["name"].startswith(("/dev/loop", "/dev/sr", "/dev/zram")):
                continue
            top = d
            while top.get("_parent"):
                top = top["_parent"]
            if live_disk and top["name"] == live_disk:
                continue
            mps = [m for m in (d.get("mountpoints") or []) if m]
            osinfo = ""
            if fs in LINUX_FS or fs in ("vfat", "ntfs"):
                if mps:
                    osinfo = _probe_root(mps[0])
                else:
                    probe = RUN / "probe"
                    rc, err = _mount(d["name"], probe, False, None, fs)
                    if rc == 0:
                        osinfo = _probe_root(probe)
                        if fs == "btrfs" and not osinfo:
                            subs = out(["btrfs", "subvolume", "list", str(probe)])
                            osinfo = "btrfs-Subvolumes: " + ", ".join(l.split()[-1] for l in subs.splitlines()[:12])
                        sh(["umount", str(probe)])
            rows.append(f"{d['name']:28} {d.get('size') or '':>8} {fs:12} {(d.get('label') or ''):16} "
                        f"{(d.get('parttypename') or ''):24} {osinfo} {'[gemountet: ' + ','.join(mps) + ']' if mps else ''}")
        return "Stick selbst ausgelassen.\n" + "\n".join(rows)
    dev = a.get("device") or ""
    if action == "luks_open":
        name = "livemcp-" + re.sub(r"[^A-Za-z0-9_-]+", "_", dev.replace("/dev/", ""))
        cmd = ["cryptsetup", "open", dev, name, "--key-file", "-"]
        if protected() or not a.get("rw"):
            cmd.insert(2, "--readonly")
        rc, o, e = sh(cmd, 120, a.get("passphrase") or "")
        return (f"Geöffnet: /dev/mapper/{name} ({'nur lesend' if '--readonly' in cmd else 'schreibbar'})"
                if rc == 0 else f"cryptsetup fehlgeschlagen: {e.strip()}"), rc != 0
    if action == "unmount":
        rc, o, e = sh(["umount", dev], 60)
        return (f"{dev} ausgehängt." if rc == 0 else e.strip()), rc != 0
    if not dev.startswith("/dev/"):
        return "device fehlt (z.B. /dev/nvme0n1p2).", True
    if a.get("rw") and protected():
        return "Schreibbares Mounten abgelehnt. " + PROTECTED_HINT, True
    fs = out(["blkid", "-o", "value", "-s", "TYPE", dev])
    name = dev.replace("/dev/", "").replace("/", "_") + (("_" + a["subvol"].strip("/@").replace("/", "_")) if a.get("subvol") else "")
    mp = MNT_BASE / name
    if os.path.ismount(mp):
        return f"Bereits gemountet: {mp} ({_probe_root(mp)})"
    rc, err = _mount(dev, mp, bool(a.get("rw")), a.get("subvol"), fs)
    if rc:
        return f"Mount fehlgeschlagen: {err}", True
    return f"{dev} ({fs}) {'schreibbar' if a.get('rw') else 'nur lesend'} gemountet unter {mp}\nErkannt: {_probe_root(mp) or '?'}"


def _list_boots(jdir):
    rc, o, e = sh(["journalctl", "-D", str(jdir), "--list-boots", "--no-pager"], 120)
    boots = []
    for line in o.splitlines():
        m = re.match(r"^\s*(-?\d+)\s+([0-9a-f]{32})\s+(.*)$", line)
        if m:
            boots.append((int(m.group(1)), m.group(2), m.group(3).strip()))
    return boots, (o + e)


@tool("installed_boot_report",
      "Analysiert die Boots eines gemounteten installierten Linux-Systems aus dessen Journal: Liste der "
      "Boots, 'Startup finished'-Zeiten, Fehler, fehlgeschlagene Units, letzte Meldungen (zeigt wo ein "
      "Boot hängen blieb) sowie Berichte der LiveMCP-Rückkehr-Unit (/var/log/livemcp).",
      {"root": S("Mountpoint des installierten Systems, z.B. /mnt/livemcp/nvme0n1p2"),
       "boot": S("Boot-Index aus der Liste (z.B. -1 für den vorletzten) oder Boot-ID; Standard: letzter Boot"),
       "tail_lines": I("Anzahl letzter Journalzeilen des Boots (Standard 80)")}, ["root"], readonly=True)
def t_installed_boot_report(a):
    root = pathlib.Path(a["root"])
    jdir = root / "var/log/journal"
    parts = []
    boots, raw = _list_boots(jdir) if jdir.exists() else ([], "kein persistentes Journal (/var/log/journal fehlt)")
    parts.append("### Boots im Journal (letzte 20)\n" + "\n".join(f"{i:4} {b} {t}" for i, b, t in boots[-20:]) if boots else f"### Boots\n{raw}")
    if boots:
        sel = a.get("boot")
        if sel and re.fullmatch(r"[0-9a-f]{32}", str(sel)):
            bid = sel
        else:
            idx = int(sel) if sel not in (None, "") else boots[-1][0]
            bid = next((b for i, b, _ in boots if i == idx), boots[-1][1])
        J = ["journalctl", "-D", str(jdir), "-b", bid, "--no-pager"]
        rc, full, e = sh(J + ["-o", "short-monotonic"], 180)
        lines = full.splitlines()
        keys = re.compile(r"Startup finished|Reached target|Failed to start|failed with result|Dependency failed|"
                          r"timed out|Timed out|start operation timed out|A start job is running|watchdog", re.I)
        parts.append(f"### Gewählter Boot {bid} ({len(lines)} Zeilen)")
        parts.append("### Schlüsselzeilen\n" + "\n".join(l for l in lines if keys.search(l))[-20000:])
        parts.append(section("Fehler (Priorität err)", J + ["-p", "err", "-o", "short-monotonic"], 120))
        n = int(a.get("tail_lines") or 80)
        parts.append(f"### Letzte {n} Zeilen dieses Boots\n" + "\n".join(lines[-n:]))
    reports = sorted((root / "var/log/livemcp").glob("*")) if (root / "var/log/livemcp").exists() else []
    if reports:
        last = reports[-1]
        parts.append(f"### LiveMCP-Testboot-Berichte: {', '.join(r.name for r in reports[-10:])}\n## neuester: {last}")
        for f in sorted(last.glob("*.txt")):
            parts.append(f"--- {f.name} ---\n{clip(f.read_text(errors='replace'), 12000)}")
    return "\n".join(parts)


RETURN_SCRIPT = """#!/bin/sh
# Von LiveMCP installiert: einmaliger Testboot-Bericht, danach Rückkehr zum USB-Stick.
# Entfernt sich selbst. Abbrechen:  systemctl stop livemcp-return.service
D=/var/log/livemcp/$(date +%Y%m%d-%H%M%S)
mkdir -p "$D"
cleanup() {
  rm -f /etc/systemd/system/multi-user.target.wants/livemcp-return.service \\
        /etc/systemd/system/livemcp-return.service /usr/local/sbin/livemcp-return
}
timeout 900 systemctl is-system-running --wait > "$D/system-state.txt" 2>&1
sleep __DELAY__
systemd-analyze time            > "$D/analyze-time.txt" 2>&1
systemd-analyze blame --no-pager > "$D/analyze-blame.txt" 2>&1
systemd-analyze critical-chain --no-pager > "$D/analyze-critical-chain.txt" 2>&1
systemctl --failed --no-pager   > "$D/failed-units.txt" 2>&1
systemctl list-jobs --no-pager  > "$D/pending-jobs.txt" 2>&1
journalctl -b -p warning --no-pager > "$D/journal-warnings.txt" 2>&1
dmesg -T                        > "$D/dmesg.txt" 2>&1
command -v efibootmgr >/dev/null && efibootmgr -v > "$D/efibootmgr.txt" 2>&1
cleanup
sync
__REBOOT__
"""

RETURN_UNIT = """[Unit]
Description=LiveMCP: Boot-Bericht sammeln und zum USB-Stick zurückkehren (einmalig)
After=multi-user.target

[Service]
Type=simple
ExecStart=/bin/sh /usr/local/sbin/livemcp-return

[Install]
WantedBy=multi-user.target
"""


@tool("test_boot_installed",
      "Testboot des installierten Linux: installiert im (rw gemounteten) System eine einmalige Unit, die "
      "nach Bootende (max. 15 min Warten) systemd-analyze/blame/critical-chain, Fehler und dmesg nach "
      "/var/log/livemcp/<zeit>/ schreibt, sich selbst entfernt und neu startet. Setzt BootNext auf 'entry', "
      "hält den Stick zuerst in der BootOrder und startet neu. Danach kommt das System von selbst zum Stick "
      "zurück -> installed_systems mount + installed_boot_report.",
      {"root": S("rw-Mountpoint des installierten Systems (installed_systems mount rw=true)"),
       "entry": S("UEFI-Boot-Nummer des installierten Systems, z.B. '0001'"),
       "wait_after_boot_s": I("Wartezeit nach Bootende vor dem Sammeln (Standard 20)"),
       "auto_return": B("nach dem Bericht automatisch rebooten (Standard true)"),
       "reboot_now": B("sofort neu starten (Standard true)")}, ["root", "entry"], destructive=True)
def t_test_boot_installed(a):
    if protected():
        return "Testboot braucht Schreibzugriff auf das installierte System. " + PROTECTED_HINT, True
    root = pathlib.Path(a["root"])
    if not (root / "etc/systemd/system").is_dir():
        return f"{root} sieht nicht wie ein systemd-Linux aus.", True
    if not os.access(root / "etc", os.W_OK) or "rw" not in out(["findmnt", "-no", "OPTIONS", str(root)]).split(","):
        return f"{root} ist nicht schreibbar gemountet – installed_systems(action=mount, rw=true) verwenden.", True
    if not efi_available():
        return "Braucht UEFI (BootNext).", True
    n = hexnum(a["entry"])
    if n not in [e["num"] for e in efi_entries()["entries"]]:
        return f"Boot{n} existiert nicht (efi_boot_info).", True
    delay = max(0, int(a.get("wait_after_boot_s") or 20))
    reboot = "systemctl reboot" if a.get("auto_return", True) else "true"
    (root / "usr/local/sbin").mkdir(parents=True, exist_ok=True)
    (root / "usr/local/sbin/livemcp-return").write_text(
        RETURN_SCRIPT.replace("__DELAY__", str(delay)).replace("__REBOOT__", reboot))
    (root / "usr/local/sbin/livemcp-return").chmod(0o755)
    (root / "etc/systemd/system/livemcp-return.service").write_text(RETURN_UNIT)
    wants = root / "etc/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / "livemcp-return.service"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("/etc/systemd/system/livemcp-return.service")
    msgs = ["Rückkehr-Unit installiert (entfernt sich nach dem Lauf selbst)."]
    ok, m = ensure_stick_first()
    msgs.append(m)
    if not ok:
        return "\n".join(msgs) + "\nAbbruch: Stick kann nicht an erste Stelle gesetzt werden.", True
    rc, o, e = sh(["efibootmgr", "-q", "-n", n])
    if rc:
        return f"BootNext fehlgeschlagen: {e}", True
    msgs.append(f"BootNext={n}.")
    sh(["sync"])
    sh(["umount", str(root)], 60)
    msgs.append(f"{root} ausgehängt.")
    if a.get("reboot_now", True):
        schedule("systemctl reboot", 5)
        msgs.append("Neustart in 5s. Erwartet: installiertes System bootet, sammelt Bericht, startet "
                    f"{'automatisch ' if a.get('auto_return', True) else 'NICHT automatisch '}zurück zum Stick.")
    return "\n".join(msgs)


# --------------------------------------------------------------------------- JSON-RPC / HTTP

def rpc_result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def rpc_error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle_rpc(msg):
    if not isinstance(msg, dict):
        return rpc_error(None, -32600, "Invalid Request")
    method, mid = msg.get("method"), msg.get("id")
    if method is None or "id" not in msg:
        return None  # Notification oder Antwort des Clients
    params = msg.get("params") or {}
    if method == "initialize":
        req = params.get("protocolVersion")
        return rpc_result(mid, {
            "protocolVersion": req if req in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "livemcp", "title": "LiveMCP Diagnose-Stick", "version": VERSION},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return rpc_result(mid, {})
    if method == "tools/list":
        return rpc_result(mid, {"tools": TOOLS})
    if method == "resources/list":
        return rpc_result(mid, {"resources": []})
    if method == "prompts/list":
        return rpc_result(mid, {"prompts": []})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if not fn:
            return rpc_error(mid, -32602, f"Unbekanntes Tool: {name}")
        log_activity(f"{name} {json.dumps(args, ensure_ascii=False)[:150] if args else ''}")
        try:
            res = fn(args)
            text, is_err = res if isinstance(res, tuple) else (res, False)
        except Exception as e:  # noqa: BLE001 – Fehler an den Client melden
            text, is_err = f"Fehler: {e}\n{traceback.format_exc()}", True
        return rpc_result(mid, {"content": [{"type": "text", "text": clip(str(text))}], "isError": bool(is_err)})
    return rpc_error(mid, -32601, f"Method not found: {method}")


PAIR_FILE = RUN / "pair-code"
_pair_lock = threading.Lock()
_pair_state = {"fails": 0, "last": 0.0}


def new_pair_code():
    code = f"{secrets.randbelow(10**6):06d}"
    RUN.mkdir(parents=True, exist_ok=True)
    PAIR_FILE.write_text(code + "\n")
    _pair_state["fails"] = 0
    return code


def check_pair_code(code):
    """Code vom Bildschirm prüfen. Gedrosselt (1 Versuch/2 s), nach 5 Fehlversuchen neuer Code,
    nach Erfolg ebenfalls neuer Code (jeder Code gilt genau einmal)."""
    with _pair_lock:
        wait = _pair_state["last"] + 2 - time.time()
        if wait > 0:
            time.sleep(wait)
        _pair_state["last"] = time.time()
        cur = readf(PAIR_FILE)
        if cur and hmac.compare_digest(str(code).strip().encode(), cur.encode()):
            new_pair_code()
            return True
        _pair_state["fails"] += 1
        if _pair_state["fails"] >= 5:
            new_pair_code()
        return False


SETUP_SH = r"""#!/bin/bash
# LiveMCP-Verbindung in Claude Code einrichten
B="__BASE__"
read -rp "Pairing-Code vom LiveMCP-Bildschirm: " code </dev/tty
r=$(curl -fsS "$B/pair?code=$code") || { echo "Code falsch oder abgelaufen – neuen Code vom Bildschirm nehmen."; exit 1; }
tok=$(printf '%s' "$r" | sed -n 's/.*"token": *"\([^"]*\)".*/\1/p')
if command -v claude >/dev/null 2>&1; then
  claude mcp remove livemcp -s user >/dev/null 2>&1
  claude mcp add --scope user --transport http livemcp "$B/mcp" --header "Authorization: Bearer $tok" \
    && echo "Fertig: MCP-Server 'livemcp' ist in Claude Code eingetragen (alle Projekte)."
else
  echo "claude nicht gefunden. Konfiguration für andere MCP-Clients:"
  printf '{"mcpServers":{"livemcp":{"type":"http","url":"%s/mcp","headers":{"Authorization":"Bearer %s"}}}}\n' "$B" "$tok"
fi
"""

SETUP_PS1 = r"""# LiveMCP-Verbindung in Claude Code einrichten (Windows)
$B = "__BASE__"
$code = Read-Host "Pairing-Code vom LiveMCP-Bildschirm"
try { $r = Invoke-RestMethod "$B/pair?code=$code" } catch { Write-Host "Code falsch oder abgelaufen - neuen Code vom Bildschirm nehmen."; return }
if (Get-Command claude -ErrorAction SilentlyContinue) {
  claude mcp remove livemcp -s user 2>$null | Out-Null
  claude mcp add --scope user --transport http livemcp "$B/mcp" --header "Authorization: Bearer $($r.token)"
  Write-Host "Fertig: MCP-Server 'livemcp' ist in Claude Code eingetragen (alle Projekte)."
} else {
  Write-Host "claude nicht gefunden. Konfiguration fuer andere MCP-Clients:"
  '{"mcpServers":{"livemcp":{"type":"http","url":"' + "$B/mcp" + '","headers":{"Authorization":"Bearer ' + $r.token + '"}}}}'
}
"""


CONNECT_CSS = """
body{font-family:system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;background:#111;color:#eee}
h1{font-size:1.4rem;color:#5fd7d7}h2{font-size:1rem;margin-top:1.6rem;color:#aaa}
pre{background:#222;padding:.8rem;border-radius:6px;white-space:pre-wrap;word-break:break-all;font-size:.85rem}
button{background:#5fd7d7;border:0;border-radius:4px;padding:.4rem .9rem;font-weight:600;cursor:pointer}
input{font-size:1.6rem;width:8ch;letter-spacing:.2em;padding:.3rem;text-align:center}
.warn{color:#e5c07b;font-size:.85rem}.err{color:#e06c75}
"""

CONNECT_PAGE = """<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>LiveMCP verbinden</title>
<style>__CSS__</style></head><body>__BODY__
<script>
function cp(id,btn){const t=document.getElementById(id).innerText;
 const done=()=>{btn.textContent='Kopiert';setTimeout(()=>btn.textContent='Kopieren',1500)};
 if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(done);return}
 const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();
 document.execCommand('copy');a.remove();done()}
</script></body></html>"""


def connect_body(base, token):
    url = base + "/mcp"
    cmd = f'claude mcp add --scope user --transport http livemcp {url} --header "Authorization: Bearer {token}"'
    cfg = json.dumps({"mcpServers": {"livemcp": {"type": "http", "url": url,
                                                 "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2)
    blocks = [("c1", "Claude Code (Terminal: Linux, macOS, WSL oder PowerShell)", cmd),
              ("c2", "Andere MCP-Clients (JSON-Konfiguration)", cfg),
              ("c3", "Nur URL und Token", f"URL:   {url}\nToken: {token}")]
    h = [f"<h1>LiveMCP – Verbindungsdaten</h1><p>Rechner: {html_escape(hardware_name())}</p>"]
    for bid, title, text in blocks:
        h.append(f"<h2>{title}</h2><pre id='{bid}'>{html_escape(text)}</pre>"
                 f"<button onclick=\"cp('{bid}',this)\">Kopieren</button>")
    h.append("<p class='warn'>Diese Seite enthält das Zugangstoken (volle root-Rechte auf dem Diagnose-System). "
             "Nicht weitergeben. Neues Token: Taste [T] auf dem Stick.</p>")
    return "".join(h)


def html_escape(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def primary_ip():
    try:
        r = json.loads(out(["ip", "-j", "route", "get", "1.1.1.1"]) or "[]")
        if r and r[0].get("prefsrc"):
            return r[0]["prefsrc"]
    except ValueError:
        pass
    for line in out(["ip", "-4", "-o", "addr", "show", "scope", "global"]).splitlines():
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", line)
        if m:
            return m.group(1)
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "LiveMCP/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    def _send(self, code, body=None, headers=None):
        data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _is_mcp(self):
        return self.path.split("?")[0].rstrip("/") == "/mcp"

    def _authorized(self):
        tok = current_token()
        h = self.headers.get("Authorization", "")
        return bool(tok) and h.startswith("Bearer ") and hmac.compare_digest(h[7:].strip().encode(), tok.encode())

    def _base(self):
        host = self.headers.get("Host") or f"livemcp.local:{PORT}"
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
            host = f"livemcp.local:{PORT}"
        return f"http://{host}"

    def _send_text(self, code, text, ctype="text/plain; charset=utf-8"):
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in ("/", "/health"):
            return self._send(200, {"name": "livemcp", "version": VERSION, "endpoint": "/mcp"})
        if path == "/setup":
            return self._send_text(200, SETUP_SH.replace("__BASE__", self._base()))
        if path == "/setup.ps1":
            return self._send_text(200, SETUP_PS1.replace("__BASE__", self._base()))
        if path == "/connect":
            code = dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("code", "")
            if code and check_pair_code(code):
                log_activity(f"Verbindungsseite geöffnet von {self.client_address[0]}")
                body = connect_body(self._base(), current_token())
            else:
                body = ("<h1>LiveMCP verbinden</h1>"
                        + ("<p class='err'>Code falsch oder schon benutzt – neuen Code vom Bildschirm nehmen.</p>" if code else "")
                        + "<form><p>Pairing-Code vom Bildschirm des Diagnose-Sticks:</p>"
                          "<input name='code' inputmode='numeric' autocomplete='off' maxlength='6' autofocus> "
                          "<button>Verbinden</button></form>")
            page = CONNECT_PAGE.replace("__CSS__", CONNECT_CSS).replace("__BODY__", body)
            return self._send_text(200, page, "text/html; charset=utf-8")
        if path == "/pair":
            code = dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("code", "")
            if check_pair_code(code):
                log_activity(f"Pairing von {self.client_address[0]}")
                return self._send(200, {"name": "livemcp", "url": self._base() + "/mcp", "token": current_token()})
            return self._send(403, {"error": "falscher oder abgelaufener Pairing-Code"})
        if self._is_mcp():
            return self._send(405, None, {"Allow": "POST"})
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        self._send(405 if self._is_mcp() else 404, None, {"Allow": "POST"})

    def do_POST(self):
        if not self._is_mcp():
            return self._send(404, {"error": "not found"})
        if not self._authorized():
            return self._send(401, {"error": "unauthorized – Header 'Authorization: Bearer <token>' fehlt/falsch"})
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            msg = json.loads(raw)
        except (ValueError, OSError):
            return self._send(400, rpc_error(None, -32700, "Parse error"))
        if isinstance(msg, list):
            res = [r for r in (handle_rpc(m) for m in msg) if r is not None]
            return self._send(200, res) if res else self._send(202)
        res = handle_rpc(msg)
        return self._send(202) if res is None else self._send(200, res)


class Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def serve():
    if not current_token():
        write_token()
    new_pair_code()
    srv = Server(("::", PORT), Handler)
    print(f"LiveMCP {VERSION} auf Port {PORT} (/mcp)", flush=True)
    srv.serve_forever()


# --------------------------------------------------------------------------- console

C = {"R": "\033[1;97;41m", "G": "\033[1;97;42m", "b": "\033[1m", "d": "\033[2m", "g": "\033[32m", "r": "\033[31m", "y": "\033[33m",
     "c": "\033[36m", "x": "\033[0m"}


def console_status():
    w = shutil.get_terminal_size((100, 30)).columns
    L = []
    hn = socket.gethostname()
    L.append(f"{C['b']}{C['c']} LiveMCP Diagnose-Stick{C['x']}  ·  {hn}  ·  {time.strftime('%a %d.%m.%Y %H:%M:%S')}")
    # Plattenschutz – immer ganz oben und unübersehbar
    if protected():
        L.append(C["G"] + " LOKALE PLATTEN GESCHÜTZT – nur Lesen (Kernel-Schreibschutz + KI-Sandbox) ".ljust(w - 1) + C["x"])
    else:
        dur = "DAUERHAFT (auch nach Neustart)" if protection_persistent() else "bis zum Neustart"
        L.append(C["R"] + f" ACHTUNG: LOKALE PLATTEN BESCHREIBBAR – {dur} ".ljust(w - 1) + C["x"])
        L.append(C["R"] + " Änderungen durch die KI sind NICHT rückgängig zu machen.  [F] = wieder schützen ".ljust(w - 1) + C["x"])
    L.append(f"{C['b']} Lokale Datenträger{C['x']}")
    rows = disk_report()
    if not rows:
        L.append(f"   {C['d']}(keine gefunden){C['x']}")
    for r in rows[:14]:
        ind = "   " + "  " * r["depth"]
        flag = f"{C['g']}schreibgeschützt{C['x']}" if r["ro"] else f"{C['r']}{C['b']}BESCHREIBBAR{C['x']}"
        desc = " ".join(x for x in (r["size"], r["fstype"], r["model"]) if x)
        L.append(f"{ind}{os.path.basename(r['name']):14} {desc[:38]:38} {flag}")
        for mp, rw in r["mounts"]:
            L.append(f"{ind}  └ gemountet {mp}  " + (f"{C['r']}{C['b']}SCHREIBEND{C['x']}" if rw else f"{C['g']}nur lesend{C['x']}"))
        for u in r["users"][:3]:
            col = C["r"] if "SCHREIBEND" in u else C["y"]
            L.append(f"{ind}  └ Zugriff {col}{u}{C['x']}")
    L.append(" " + "─" * (w - 2))
    # Netzwerk
    L.append(f"{C['b']} Netzwerk{C['x']}")
    ips = []
    try:
        links = json.loads(out(["ip", "-j", "addr"]) or "[]")
    except ValueError:
        links = []
    devstate = {}
    for line in out(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev"]).splitlines():
        p = line.split(":")
        if len(p) >= 4:
            devstate[p[0]] = (p[1], p[2], ":".join(p[3:]))
    for l in links:
        if l["ifname"] == "lo":
            continue
        addrs = [f"{x['local']}/{x['prefixlen']}" for x in l.get("addr_info", []) if x["family"] == "inet"]
        ips += [x["local"] for x in l.get("addr_info", []) if x["family"] == "inet"]
        typ, st, conn = devstate.get(l["ifname"], ("", l.get("operstate", ""), ""))
        col = C["g"] if addrs else C["d"]
        extra = f"WLAN: {conn}" if typ == "wifi" and conn else ("WLAN: nicht verbunden" if typ == "wifi" else conn)
        L.append(f"   {col}{l['ifname']:14} {st[:14]:14} {', '.join(addrs) or '–':22}{C['x']} {extra}")
    # MCP
    active = out(["systemctl", "is-active", "livemcp-server"]) == "active"
    tok = current_token()
    L.append(f"{C['b']} MCP-Server{C['x']}  {C['g'] + '● läuft' if active else C['r'] + '● gestoppt'}{C['x']}  Port {PORT}")
    host = ips[0] if ips else "<IP>"
    for ip in ips[:3]:
        L.append(f"   URL    http://{ip}:{PORT}/mcp")
    L.append(f"   URL    http://{hn}.local:{PORT}/mcp   (mDNS)")
    L.append(f"   Token  {C['y']}{tok or '(noch keins)'}{C['x']}")
    L.append(f"{C['b']} Verbinden – auf deinem Rechner ausführen, dann Code eingeben:{C['x']}  "
             f"Code {C['b']}{C['y']}{readf(RUN / 'pair-code') or '------'}{C['x']}")
    L.append(f"   Linux/WSL/macOS:  curl -s http://{host}:{PORT}/setup | bash")
    L.append(f"   Windows:          irm http://{host}:{PORT}/setup.ps1 | iex")
    # System
    L.append(f"{C['b']} System{C['x']}")
    L.append(f"   Hardware  {hardware_name()[:w - 14]}")
    if efi_available():
        info = efi_entries()
        num = stick_entry(info)
        first = bool(num) and info["BootOrder"][:1] == [num]
        sf = (C["g"] + f"ja (Boot{num})") if first else (C["y"] + "nein – [U] drücken")
        L.append(f"   UEFI      ja · Secure Boot {secure_boot_state()} · Stick zuerst: {sf}{C['x']}"
                 + (f" · BootNext {info['BootNext']}" if info["BootNext"] else ""))
    else:
        L.append(f"   UEFI      {C['y']}nein (Legacy) – Bootreihenfolge nur im BIOS änderbar{C['x']}")
    if is_persistent():
        L.append(f"   Daten     {C['g']}persistent{C['x']} ({readf(RUN / 'data-device')}, frei: {out(['df', '-h', '--output=avail', '/data']).splitlines()[-1].strip()})")
    else:
        L.append(f"   Daten     {C['y']}nur RAM{C['x']} – keine Datenpartition (Logs/WLAN/Token gehen beim Neustart verloren)")
    exp = load_json(host_dir() / "experiment.json")
    if exp.get("label"):
        L.append(f"{C['b']} Messreihe{C['x']}  {C['y']}{exp['label']}{C['x']}  ·  Starts: {exp.get('boots', 0)}"
                 + ("  (gilt ab dem nächsten Start)" if exp.get("set_in_boot") == readf("/proc/sys/kernel/random/boot_id") else ""))
    # Aktivität
    L.append(f"{C['b']} Letzte KI-Aktionen{C['x']}")
    act = ACTIVITY.read_text().splitlines()[-6:] if ACTIVITY.exists() else []
    L += [f"   {C['d']}{x[:w - 4]}{C['x']}" for x in act] or [f"   {C['d']}(noch keine){C['x']}"]
    L.append(" " + "─" * (w - 2))
    L.append(f" {C['b']}[W]{C['x']} WLAN verbinden  {C['b']}[N]{C['x']} Netzwerk bearbeiten  {C['b']}[S]{C['x']} Shell  "
             f"{C['b']}[U]{C['x']} Stick zuerst booten")
    L.append(f" {C['b']}[F]{C['x']} " + ("Platten zum Schreiben freigeben" if protected() else
             f"{C['R']} Platten wieder schützen {C['x']}") +
             f"  {C['b']}[Q]{C['x']} QR-Code zum Verbinden  {C['b']}[T]{C['x']} neues Token  "
             f"{C['b']}[R]{C['x']} Neustart  {C['b']}[P]{C['x']} Ausschalten")
    print("\033[H" + "\n".join(x + "\033[K" for x in L) + "\033[J", end="", flush=True)


# --------------------------------------------------------------------------- main

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd == "console-status":
        console_status()
    elif cmd == "record-boot":
        d, s = record_boot()
        print(f"Boot protokolliert: {d}\n{json.dumps(s['times'])}")
    elif cmd == "stick-first":
        ok, m = ensure_stick_first()
        print(m)
        sys.exit(0 if ok else 1)
    elif cmd == "connect-url":
        ip = primary_ip()
        if not ip:
            print("")
            sys.exit(1)
        print(f"http://{ip}:{PORT}/connect?code={readf(RUN / 'pair-code')}")
    elif cmd == "protect":
        print("\n".join(protect_disks()))
    elif cmd == "unlock":
        print("\n".join(unlock_disks(persistent="--persistent" in sys.argv)))
    elif cmd == "boot-protection":
        print("\n".join(boot_protection()))
    elif cmd == "disk-list":
        print(disk_report_text())
    elif cmd == "new-token":
        print(write_token())
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
