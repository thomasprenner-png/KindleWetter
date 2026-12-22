#!/bin/sh
# Stromsparender Deep-Sleep-Daemon (rtcwake / Suspend-to-RAM) fuer Kindle Keyboard (Kindle 3).
# Ablageort auf dem Kindle: /mnt/us/wetter/weather-daemon.sh
#
# Funktionsweise:
# - Stoppt Amazon-UI (framework) und powerd, damit nichts ueber das Wetterbild zeichnet.
# - Schaltet WLAN nur kurz fuer den Bildabruf ein, zeigt das PNG via update-weather.sh an,
#   schaltet WLAN wieder aus und legt den Kindle bis zum naechsten Termin per RTC in Deep-Sleep.
# - Aktualisiert tagsueber jeweils um :02 und :32 (passend zum GitHub-Actions-Takt :00/:30).
# - Nachtruhe: Nach dem 23:32-Update schlaeft der Kindle durch bis 05:02 Uhr morgens.
#
# Benutzung:
#   /mnt/us/wetter/weather-daemon.sh --test   # 1 Durchlauf + 30 Sek. RTC-Schlaf zum Testen
#   /mnt/us/wetter/weather-daemon.sh </dev/null >/dev/null 2>&1 &   # Dauerbetrieb
#
# Beenden:
#   touch /mnt/us/wetter/STOP   (oder Kindle neu starten / Power-Schalter 15 Sek. halten)

set -u
trap '' HUP

# Europaeische Zeitzone (Wien, inkl. Sommer-/Winterzeit) fuer korrekte Nachtruhe
export TZ="CET-1CEST,M3.5.0/2,M10.5.0/3"

WORK_DIR="/mnt/us/wetter"
UPDATE_SCRIPT="${WORK_DIR}/update-weather.sh"
STOP_FILE="${WORK_DIR}/STOP"
LOG_FILE="${WORK_DIR}/weather.log"
PID_FILE="/tmp/weather-daemon.pid"

NIGHT_START_HOUR=0    # 00:00
NIGHT_END_HOUR=5      # 05:00 (erstes Morgen-Update um 05:02)
WAKE_MINUTE_OFFSET=2  # :02 und :32 (2 Minuten nach GitHub Actions :00/:30)
WIFI_TIMEOUT=105      # Max. Sekunden warten auf WLAN-Verbindung
LOW_BATT_PCT=10       # Warnung am unteren Rand unter 10% Akku
RESOLV_BAK="/tmp/wetter_resolv.conf.bak"
FAIL_COUNT=0

TEST_MODE=0
if [ "${1:-}" = "--test" ]; then
    TEST_MODE=1
fi

mkdir -p "$WORK_DIR"

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$LOG_FILE"
    # Logdatei klein halten (max. ~200 Zeilen)
    if [ -f "$LOG_FILE" ] && [ "$(wc -l < "$LOG_FILE" 2>/dev/null || echo 0)" -gt 250 ]; then
        tail -n 150 "$LOG_FILE" > "${LOG_FILE}.tmp" && mv "${LOG_FILE}.tmp" "$LOG_FILE"
    fi
}

wifi_on() {
    if ! lsmod 2>/dev/null | grep -q '^ar6000 '; then
        modprobe ar6000 >/dev/null 2>&1 || true
        sleep 2
        if [ -x /etc/init.d/wifid ]; then
            /etc/init.d/wifid start >/dev/null 2>&1 || true
        fi
        sleep 3
    fi

    # 1. Warten bis wlan0 eine echte IPv4-Adresse hat (nicht 169.254.x.x)
    #    Alle 10s LIPC erneut anstossen, falls wifid beim ersten Aufruf noch nicht bereit war
    i=0
    GOT_IP=0
    while [ "$i" -lt "$WIFI_TIMEOUT" ]; do
        if [ $((i % 10)) -eq 0 ] && command -v lipc-set-prop >/dev/null 2>&1; then
            lipc-set-prop com.lab126.cmd wirelessEnable 1 2>/dev/null || true
            lipc-set-prop com.lab126.wifid enable 1 2>/dev/null || true
        fi
        if [ "$i" -eq 50 ] || [ "$i" -eq 80 ]; then
            log "WLAN noch ohne IP nach ${i}s - kompletter Reset von wifid + ar6000"
            ifconfig wlan0 down 2>/dev/null || true
            if [ -x /etc/init.d/wifid ]; then
                /etc/init.d/wifid stop >/dev/null 2>&1 || true
            fi
            sleep 1
            rmmod ar6000 2>/dev/null || true
            sleep 2
            modprobe ar6000 >/dev/null 2>&1 || true
            sleep 2
            if [ -x /etc/init.d/wifid ]; then
                /etc/init.d/wifid start >/dev/null 2>&1 || true
            fi
            sleep 3
        fi
        IP=$(ifconfig wlan0 2>/dev/null | sed -n 's/.*inet addr:\([0-9.]*\).*/\1/p')
        case "$IP" in
            ""|127.*|169.254.*)
                ;;
            *)
                GOT_IP=1
                log "WLAN verbunden (${IP} nach ${i}s)"
                break
                ;;
        esac
        sleep 1
        i=$((i + 1))
    done

    if [ "$GOT_IP" -ne 1 ]; then
        return 1
    fi

    # 2. Kurz warten bis DNS (/etc/resolv.conf) bereit ist; notfalls Backup wiederherstellen
    j=0
    while [ "$j" -lt 6 ]; do
        if grep -q 'nameserver' /etc/resolv.conf 2>/dev/null; then
            break
        fi
        sleep 1
        j=$((j + 1))
    done
    if ! grep -q 'nameserver' /etc/resolv.conf 2>/dev/null && [ -s "$RESOLV_BAK" ]; then
        cp "$RESOLV_BAK" /etc/resolv.conf 2>/dev/null || true
        log "DNS aus Backup wiederhergestellt"
    fi

    # 3. Kurz warten bis DNS-Aufloesung/Route fuer den Server wirklich klappt
    k=0
    while [ "$k" -lt 10 ]; do
        if ping -c 1 -W 2 wetter.thomas-prenner.at >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        k=$((k + 1))
    done

    # Auch wenn ICMP geblockt waere, mit aktiver IP + DNS trotzdem versuchen
    return 0
}

wifi_off() {
    if command -v lipc-set-prop >/dev/null 2>&1; then
        lipc-set-prop com.lab126.wifid enable 0 2>/dev/null || true
        lipc-set-prop com.lab126.cmd wirelessEnable 0 2>/dev/null || true
    fi
    sleep 2
    # Kindle 3: ar6000-Treiber blockiert sonst "echo mem > /sys/power/state" (-16 EBUSY)
    if lsmod 2>/dev/null | grep -q '^ar6000 '; then
        ifconfig wlan0 down 2>/dev/null || true
        if [ -x /etc/init.d/wifid ]; then
            /etc/init.d/wifid stop >/dev/null 2>&1 || true
        fi
        sleep 1
        rmmod ar6000 2>/dev/null || true
    fi
    i=0
    while [ "$i" -lt 8 ]; do
        if ! lsmod 2>/dev/null | grep -q '^ar6000 '; then
            break
        fi
        sleep 1
        rmmod ar6000 2>/dev/null || true
        i=$((i + 1))
    done
    if lsmod 2>/dev/null | grep -q '^ar6000 '; then
        log "Warnung: ar6000 konnte nicht entladen werden"
    else
        log "WLAN/ar6000 sauber entladen"
    fi
}

check_battery() {
    BATT_RAW=""
    if command -v gasgauge-info >/dev/null 2>&1; then
        BATT_RAW=$(gasgauge-info -s 2>/dev/null || gasgauge-info -c 2>/dev/null || true)
    elif [ -r /sys/devices/system/yoshi_battery/yoshi_battery0/battery_capacity ]; then
        BATT_RAW=$(cat /sys/devices/system/yoshi_battery/yoshi_battery0/battery_capacity 2>/dev/null || true)
    fi
    BATT_NUM=$(printf '%s' "$BATT_RAW" | tr -dc '0-9')
    if [ -n "$BATT_NUM" ]; then
        log "Akku: ${BATT_NUM}%"
        if [ "$BATT_NUM" -le "$LOW_BATT_PCT" ]; then
            eips 1 38 "Akku schwach (${BATT_NUM}%) - bitte laden"
        fi
    fi
}

# Berechnet Schlafdauer in Sekunden bis zum naechsten :02 / :32 (bzw. 05:02 bei Nachtruhe)
calc_sleep_seconds() {
    H=$(date '+%H')
    M=$(date '+%M')
    S=$(date '+%S')
    H=${H#0}
    M=${M#0}
    S=${S#0}
    NOW_SECS=$((H * 3600 + M * 60 + S))
    MORNING_TARGET=$((NIGHT_END_HOUR * 3600 + WAKE_MINUTE_OFFSET * 60))

    # Falls aktuell Nachtruhe (00:00 - 04:59): direkt bis 05:02 schlafen
    if [ "$H" -ge "$NIGHT_START_HOUR" ] && [ "$H" -lt "$NIGHT_END_HOUR" ]; then
        DIFF=$((MORNING_TARGET - NOW_SECS))
        if [ "$DIFF" -lt 60 ]; then
            DIFF=60
        fi
        echo "$DIFF"
        return 0
    fi

    # Naechsten 30-Minuten-Slot (:02 oder :32) bestimmen
    if [ "$M" -lt "$WAKE_MINUTE_OFFSET" ]; then
        NEXT_SECS=$((H * 3600 + WAKE_MINUTE_OFFSET * 60))
    elif [ "$M" -lt $((30 + WAKE_MINUTE_OFFSET)) ]; then
        NEXT_SECS=$((H * 3600 + (30 + WAKE_MINUTE_OFFSET) * 60))
    else
        NEXT_SECS=$(((H + 1) * 3600 + WAKE_MINUTE_OFFSET * 60))
    fi

    # Falls der naechste Slot nach Mitternacht (>= 24:00) in der Nachtruhe liegt: bis 05:02 schlafen
    if [ "$NEXT_SECS" -ge 86400 ]; then
        DIFF=$(((86400 - NOW_SECS) + MORNING_TARGET))
    else
        DIFF=$((NEXT_SECS - NOW_SECS))
    fi

    if [ "$DIFF" -lt 60 ]; then
        DIFF=60
    fi
    echo "$DIFF"
}

sleep_rtc() {
    SEC="$1"
    sync
    sleep 1
    T_START=$(date '+%s')

    # 1. Kindle 3 (Kindle Keyboard) natives Interface: mxc_rtc.0/wakeup_enable (relative Sekunden)
    if [ -w /sys/devices/platform/mxc_rtc.0/wakeup_enable ]; then
        log "Deep-Sleep per mxc_rtc.0 fuer ${SEC}s"
        echo 0 > /sys/devices/platform/mxc_rtc.0/wakeup_enable 2>/dev/null || true
        if echo "$SEC" > /sys/devices/platform/mxc_rtc.0/wakeup_enable 2>/dev/null; then
            { echo mem > /sys/power/state; } 2>> "$LOG_FILE" || true
            T_END=$(date '+%s')
            ELAPSED=$((T_END - T_START))
            log "Nach Suspend aufgewacht (vergangen: ${ELAPSED}s von ${SEC}s)"
            # Falls Kernel Suspend abgelehnt hat (z.B. USB angesteckt), Restzeit normal warten
            REMAIN=$((SEC - ELAPSED))
            if [ "$REMAIN" -gt 5 ]; then
                log "Suspend vorzeitig beendet (USB aktiv?) - warte Restzeit ${REMAIN}s"
                sleep "$REMAIN"
            fi
            return 0
        fi
    fi

    # 2. Fallback: rtcwake-Binary
    if command -v rtcwake >/dev/null 2>&1; then
        RTC_DEV="${RTC_DEV:-/dev/rtc1}"
        [ -e "$RTC_DEV" ] || RTC_DEV="/dev/rtc0"
        log "Deep-Sleep per rtcwake (${RTC_DEV}) fuer ${SEC}s"
        if rtcwake -d "$RTC_DEV" -m mem -s "$SEC" >> "$LOG_FILE" 2>&1; then
            return 0
        fi
        log "Warnung: rtcwake fehlgeschlagen, versuche sysfs-Fallback"
    fi

    # 3. Fallback: Sysfs wakealarm + Suspend-to-RAM
    WAKE_EPOCH=$(($(date '+%s') + SEC))
    for WAKE_NODE in /sys/class/rtc/rtc1/wakealarm /sys/class/rtc/rtc0/wakealarm; do
        if [ -w "$WAKE_NODE" ]; then
            log "Deep-Sleep per ${WAKE_NODE} fuer ${SEC}s"
            echo 0 > "$WAKE_NODE" 2>/dev/null || true
            if echo "$WAKE_EPOCH" > "$WAKE_NODE" 2>/dev/null; then
                { echo mem > /sys/power/state; } 2>> "$LOG_FILE" || true
                T_END=$(date '+%s')
                ELAPSED=$((T_END - T_START))
                REMAIN=$((SEC - ELAPSED))
                if [ "$REMAIN" -gt 5 ]; then
                    sleep "$REMAIN"
                fi
                return 0
            fi
        fi
    done

    # 4. Fallback ohne Hardware-Suspend
    log "Kein RTC-Wake-Interface gefunden - normaler sleep fuer ${SEC}s"
    sleep "$SEC"
}

run_cycle() {
    log "Starte Update-Zyklus"
    if wifi_on; then
        if grep -q 'nameserver' /etc/resolv.conf 2>/dev/null; then
            cp /etc/resolv.conf "$RESOLV_BAK" 2>/dev/null || true
        fi
        if "$UPDATE_SCRIPT" --force >> "$LOG_FILE" 2>&1; then
            log "Wetterbild erfolgreich aktualisiert"
            FAIL_COUNT=0
        else
            FAIL_COUNT=$((FAIL_COUNT + 1))
            log "Fehler beim Abruf/Anzeigen des Wetterbildes (Versuch ${FAIL_COUNT})"
        fi
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
        log "WLAN-Verbindung fehlgeschlagen (Timeout ${WIFI_TIMEOUT}s, Versuch ${FAIL_COUNT})"
        # Erst ab 2 Fehlversuchen in Folge Hinweis am Bildschirm zeigen, damit ein einzelner Aussetzer das Bild nicht stoert
        if [ "$FAIL_COUNT" -ge 2 ]; then
            eips 1 38 "WLAN-Fehler ($(date '+%H:%M'))"
        fi
    fi
    check_battery
    wifi_off
}

# --- Start ---
# Falls bereits eine aeltere Instanz laeuft, diese zuerst sauber beenden (verhindert Doppel-Laeufe)
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$OLD_PID" ] && [ "$OLD_PID" != "$$" ]; then
        kill "$OLD_PID" 2>/dev/null || true
        sleep 1
    fi
fi
echo "$$" > "$PID_FILE"

rm -f "$STOP_FILE"
log "=== weather-daemon gestartet (PID=$$, TEST_MODE=${TEST_MODE}) ==="

# Amazon-Oberflaeche & Power-Daemon stoppen (verhindert Bildschirmschoner/Overlays)
/etc/init.d/framework stop >/dev/null 2>&1 || true
/etc/init.d/powerd stop >/dev/null 2>&1 || true
sleep 2

if [ "$TEST_MODE" -eq 1 ]; then
    echo "Testmodus: 1. Abruf -> 30s RTC-Schlaf -> 2. Abruf"
    run_cycle
    echo "Gehe jetzt fuer 30 Sekunden in Deep-Sleep..."
    sleep_rtc 30
    echo "Wieder aufgewacht! Starte 2. Abruf..."
    run_cycle
    echo "Test erfolgreich abgeschlossen. Log: ${LOG_FILE}"
    exit 0
fi

while true; do
    if [ -f "$STOP_FILE" ]; then
        log "STOP-Datei gefunden - beende Daemon"
        rm -f "$STOP_FILE"
        exit 0
    fi

    run_cycle

    if [ -f "$STOP_FILE" ]; then
        log "STOP-Datei gefunden - beende Daemon"
        rm -f "$STOP_FILE"
        exit 0
    fi

    SLEEP_SEC=$(calc_sleep_seconds)
    sleep_rtc "$SLEEP_SEC"
done
