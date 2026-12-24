#!/bin/sh
# Wetterbild (und taegliche Wien-Fact-Seite) auf dem Kindle Keyboard (Kindle 3, 600x800) abrufen und anzeigen.
# Ablageort auf dem Kindle: /mnt/us/wetter/update-weather.sh
#
# Wichtig: Der alte Kindle Keyboard beherrscht kein modernes TLS 1.2/1.3.
# Die URLs muessen daher ueber unverschluesseltes HTTP (ohne HTTPS-Redirect) erreichbar sein.

set -u

export PATH="/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin"
# Europaeische Zeitzone (Wien, inkl. Sommer-/Winterzeit)
export TZ="CET-1CEST,M3.5.0/2,M10.5.0/3"

BASE_URL="http://wetter.thomas-prenner.at"
IMAGE_URL="${BASE_URL}/wetter.png"
FACT_URL="${BASE_URL}/fact.png"
FACT_DATE_URL="${BASE_URL}/fact_date.txt"

WORK_DIR="/mnt/us/wetter"
IMG_PATH="${WORK_DIR}/wetter.png"
FACT_PATH="${WORK_DIR}/fact.png"
FACT_DATE_FILE="${WORK_DIR}/fact_date.txt"
TMP_IMG="${WORK_DIR}/wetter.png.tmp.$$"
TMP_FACT="${WORK_DIR}/fact.png.tmp.$$"
TMP_DATE="${WORK_DIR}/fact_date.tmp.$$"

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

# Hilfsfunktion: BusyBox wget am Kindle 3 kennt kein -T und kann sonst ewig haengen.
# Diese Funktion bricht jeden Download nach spaetestens $3 Sekunden hart ab.
fetch_with_timeout() {
    URL="$1"
    OUT="$2"
    MAX_SEC="${3:-25}"

    rm -f "$OUT"
    wget -q -O "$OUT" "$URL" &
    WGET_PID=$!
    W_ELAPSED=0
    while kill -0 "$WGET_PID" 2>/dev/null; do
        if [ "$W_ELAPSED" -ge "$MAX_SEC" ]; then
            kill -9 "$WGET_PID" 2>/dev/null || true
            break
        fi
        sleep 1
        W_ELAPSED=$((W_ELAPSED + 1))
    done

    if wait "$WGET_PID" 2>/dev/null && [ -s "$OUT" ]; then
        return 0
    fi
    rm -f "$OUT"
    return 1
}

is_valid_png() {
    FILE="$1"
    [ -s "$FILE" ] || return 1
    MAGIC=$(dd if="$FILE" bs=1 skip=1 count=3 2>/dev/null)
    [ "$MAGIC" = "PNG" ]
}

# Taegliche Wien-Fact-Seite lokal mitziehen (nur wenn neu oder noch nicht vorhanden)
sync_daily_fact() {
    TS=$(date +%s)
    NEED_FACT=0
    REMOTE_DATE=""

    if fetch_with_timeout "${FACT_DATE_URL}?t=${TS}" "$TMP_DATE" 10; then
        REMOTE_DATE=$(tr -d '\r\n ' < "$TMP_DATE" 2>/dev/null || true)
        rm -f "$TMP_DATE"
    fi

    LOCAL_DATE=$(tr -d '\r\n ' < "$FACT_DATE_FILE" 2>/dev/null || true)
    if [ ! -s "$FACT_PATH" ]; then
        NEED_FACT=1
    elif [ -n "$REMOTE_DATE" ] && [ "$REMOTE_DATE" != "$LOCAL_DATE" ]; then
        NEED_FACT=1
    fi

    if [ "$NEED_FACT" -eq 1 ]; then
        if fetch_with_timeout "${FACT_URL}?t=${TS}" "$TMP_FACT" 20 && is_valid_png "$TMP_FACT"; then
            mv "$TMP_FACT" "$FACT_PATH"
            if [ -n "$REMOTE_DATE" ]; then
                printf '%s\n' "$REMOTE_DATE" > "$FACT_DATE_FILE"
            else
                date '+%Y-%m-%d' > "$FACT_DATE_FILE"
            fi
        else
            rm -f "$TMP_FACT"
        fi
    fi
}

rm -f "$TMP_IMG" "${WORK_DIR}/wetter.png.tmp"

if fetch_with_timeout "${IMAGE_URL}?t=$(date +%s)" "$TMP_IMG" 25 && is_valid_png "$TMP_IMG"; then
    mv "$TMP_IMG" "$IMG_PATH"
    eips -c
    eips -c
    eips -g "$IMG_PATH"
    # Nebenbei pruefen, ob eine neue taegliche Wien-Fact-Seite bereitsteht (darf nie abbrechen)
    sync_daily_fact || true
    exit 0
fi

rm -f "$TMP_IMG"

# Falls Download fehlschlaegt: letztes gueltiges Bild behalten und kleinen Hinweis anzeigen
if [ -f "$IMG_PATH" ]; then
    eips -g "$IMG_PATH"
fi
eips 1 38 "Offline / Update fehlgeschlagen ($(date '+%H:%M'))"
exit 1
