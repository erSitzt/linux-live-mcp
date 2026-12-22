#!/usr/bin/env python3
"""Build-Zeit: live-boot darf nach dem Live-Medium NIE andere Datenträger durchsuchen.
Ohne Patch mountet live-boot jede Partition 'ro' zum Nachsehen – ext4/xfs spielen dabei ein
offenes Journal zurück, d.h. es wird auf die interne Platte geschrieben. Zusammen mit dem
Bootparameter live-media=/dev/livemcp-medium wird nur noch das ISO geprüft."""
import sys

p = "/usr/lib/live/boot/9990-misc-helpers.sh"
s = open(p).read()
old = ('\t\t\t\tif check_dev "null" "${LIVE_MEDIA}" "skip_uuid_check"\n'
       '\t\t\t\tthen\n'
       '\t\t\t\t\treturn 0\n'
       '\t\t\t\tfi\n')
if old not in s:
    sys.exit("live-boot-Patch: Muster nicht gefunden – live-boot-Version prüfen!")
s = s.replace(old, old + "\t\t\t\t# LiveMCP: keine anderen Datenträger durchsuchen\n\t\t\t\treturn 1\n", 1)
open(p, "w").write(s)
print("live-boot gepatcht: Suche nur auf live-media")
