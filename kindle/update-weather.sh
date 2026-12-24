#!/bin/sh
# Wetterbild auf dem Kindle Keyboard (Kindle 3, 600x800) abrufen und anzeigen.
# Ablageort auf dem Kindle z. B.: /mnt/us/wetter/update-weather.sh
#
# Wichtig: Der alte Kindle Keyboard beherrscht kein modernes TLS 1.2/1.3.
# Die URL muss daher ueber unverschluesseltes HTTP (ohne HTTPS-Redirect) erreichbar sein.

set -u

# Europaeische Zeitzone (Wien, inkl. Sommer-/Winterzeit)
export TZ="CET-1CEST,M3.5.0/2,M10.5.0/3"

IMAGE_URL="http://wetter.thomas-prenner.at/wetter.png"
WORK_DIR="/mnt/us/wetter"
IMG_PATH="${WORK_DIR}/wetter.png"
TMP_IMG="${WORK_DIR}/wetter.png.tmp.$$"

# Nachtruhe: zwischen 00:00 und 04:59 Uhr nicht aktualisieren (erst wieder ab 05:00)
# Mit "--force" laesst sich das Skript auch nachts manuell testen.
if [ "${1:-}" != "--force" ]; then
    HOUR=$(date '+%H')
    case "$HOUR" in
        00|01|02|03|04)
            exit 0
            ;;
    esac
fi

mkdir -p "$WORK_DIR"

# Optional beim Dauerbetrieb (einmalig nach Boot oder im Startskript ausfuehren):
# /etc/init.d/framework stop
# /etc/init.d/powerd stop
# Oder nur Bildschirmschoner deaktivieren:
# lipc-set-prop com.lab126.powerd preventScreenSaver 1

rm -f "$TMP_IMG" "${WORK_DIR}/wetter.png.tmp"

# Bild mit hartem 25-Sekunden-Watchdog herunterladen
# (BusyBox wget am Kindle 3 kennt kein -T und kann sonst bei halboffener Verbindung ewig haengen!)
wget -q -O "$TMP_IMG" "${IMAGE_URL}?t=$(date +%s)" &
WGET_PID=$!
W_ELAPSED=0
while kill -0 "$WGET_PID" 2>/dev/null; do
    if [ "$W_ELAPSED" -ge 25 ]; then
        kill -9 "$WGET_PID" 2>/dev/null || true
        break
    fi
    sleep 1
    W_ELAPSED=$((W_ELAPSED + 1))
done

if wait "$WGET_PID" 2>/dev/null && [ -s "$TMP_IMG" ]; then
    # Pruefen, ob wirklich eine PNG-Datei geliefert wurde (Bytes 2-4 = "PNG")
    MAGIC=$(dd if="$TMP_IMG" bs=1 skip=1 count=3 2>/dev/null)
    if [ "$MAGIC" = "PNG" ]; then
        mv "$TMP_IMG" "$IMG_PATH"
        eips -c
        eips -c
        eips -g "$IMG_PATH"
        exit 0
    fi
fi

rm -f "$TMP_IMG"

# Falls Download fehlschlaegt: letztes gueltiges Bild behalten und kleinen Hinweis anzeigen
if [ -f "$IMG_PATH" ]; then
    eips -g "$IMG_PATH"
fi
eips 1 38 "Offline / Update fehlgeschlagen ($(date '+%H:%M'))"
exit 1
