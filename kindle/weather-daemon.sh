#!/bin/sh
# Stromsparender Deep-Sleep-Daemon (RTC / Suspend-to-RAM) fuer Kindle Keyboard (Kindle 3).
# Ablageort auf dem Kindle: /mnt/us/wetter/weather-daemon.sh
#
# Funktionsweise:
# - Stoppt Amazon-UI (framework), powerd und das 3G-Modem (wand / wancontrol wanoff).
# - Schaltet WLAN nur kurz fuer den Bildabruf ein, zeigt wetter.png an, laedt 1x taeglich
#   auch fact.png ("Heute in Wien") lokal mit herunter, entlaedt WLAN und legt den Kindle
#   per mxc_rtc.0 bis zum naechsten Termin in echten Deep-Sleep.
# - Tastendruck / Power-Schalter im Deep-Sleep schaltet sofort (offline, <1s) zwischen
#   Wetter <-> "Heute in Wien" um; beim naechsten Wetter-Update geht es automatisch zurueck
#   auf das Wetterbild.
# - Bei angestecktem USB-Kabel (Mac/PC) wird der Deep-Sleep pausiert, damit ssh kindle
#   jederzeit sofort funktioniert; nach dem Abziehen faellt er automatisch in Deep-Sleep.
# - Aktualisiert tagsueber jeweils um :02 und :32; Nachtruhe von 23:32 bis 05:02 Uhr.
#
# Benutzung:
#   /mnt/us/wetter/weather-daemon.sh --test   # 1 Durchlauf + 30 Sek. RTC-Schlaf zum Testen
#   (trap '' HUP; sleep 5; /mnt/us/wetter/weather-daemon.sh) </dev/null >/dev/null 2>&1 &
#
# Beenden:
#   touch /mnt/us/wetter/STOP   (oder Kindle neu starten / Power-Schalter 15 Sek. halten)

set -u
trap '' HUP

export PATH="/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin"
# Europaeische Zeitzone (Wien, inkl. Sommer-/Winterzeit) fuer korrekte Nachtruhe
export TZ="CET-1CEST,M3.5.0/2,M10.5.0/3"

WORK_DIR="/mnt/us/wetter"
UPDATE_SCRIPT="${WORK_DIR}/update-weather.sh"
WEATHER_IMG="${WORK_DIR}/wetter.png"
FACT_IMG="${WORK_DIR}/fact.png"
STOP_FILE="${WORK_DIR}/STOP"
LOG_FILE="${WORK_DIR}/weather.log"
PID_FILE="/tmp/weather-daemon.pid"
KEY_FLAG="/tmp/weather-key.flag"

NIGHT_START_HOUR=0    # 00:00
NIGHT_END_HOUR=5      # 05:00 (erstes Morgen-Update um 05:02)
WAKE_MINUTE_OFFSET=2  # :02 und :32 (2 Minuten nach GitHub Actions :00/:30)
WIFI_TIMEOUT=105      # Max. Sekunden warten auf WLAN-Verbindung
LOW_BATT_PCT=10       # Warnung am unteren Rand unter 10% Akku
RESOLV_BAK="${WORK_DIR}/resolv.conf.bak"
FAIL_COUNT=0
CURRENT_PAGE="wetter"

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

is_usb_connected() {
    # Auf Kindle 3 (luigi) meldet fsl-usb2-udc/connected "1", sobald ein USB-Host (Mac/PC) dransteckt.
    if [ -r /sys/devices/platform/fsl-usb2-udc/connected ]; then
        CONN=$(cat /sys/devices/platform/fsl-usb2-udc/connected 2>/dev/null || echo 0)
        [ "$CONN" = "1" ] && return 0
    fi
    return 1
}

wan_off() {
    # Auf 3G-Modellen (z. B. B00A / k3gb) 3G-Modem komplett abschalten:
    # spart massiv Strom und verhindert, dass fsl-ehci den Deep-Sleep abbricht!
    # Wichtig: BusyBox /bin/sh am Kindle 3 kennt kein "command -v" -> direkte Pfade nutzen!
    if [ -x /etc/init.d/wand ]; then
        /etc/init.d/wand stop >/dev/null 2>&1 || true
    fi
    if [ -x /usr/sbin/wancontrol ]; then
        /usr/sbin/wancontrol wanoffkill >/dev/null 2>&1 || /usr/sbin/wancontrol wanoff >/dev/null 2>&1 || true
    fi
    if [ -w /sys/devices/platform/fsl-ehci.0/usb1/power/wakeup ]; then
        echo disabled > /sys/devices/platform/fsl-ehci.0/usb1/power/wakeup 2>/dev/null || true
    fi
}

show_page() {
    TARGET="$1"
    if [ "$TARGET" = "fact" ] && [ -s "$FACT_IMG" ]; then
        eips -c
        eips -c
        eips -g "$FACT_IMG"
        CURRENT_PAGE="fact"
        log "Zeige Seite: Heute in Wien (fact.png)"
    elif [ -s "$WEATHER_IMG" ]; then
        eips -c
        eips -c
        eips -g "$WEATHER_IMG"
        CURRENT_PAGE="wetter"
        log "Zeige Seite: Wetter (wetter.png)"
    fi
}

toggle_page() {
    if [ "$CURRENT_PAGE" = "wetter" ]; then
        if [ -s "$FACT_IMG" ]; then
            show_page "fact"
        else
            log "Hinweis: fact.png noch nicht vorhanden"
            eips 1 38 "Wien-Fact wird beim naechsten Update geladen..."
        fi
    else
        show_page "wetter"
    fi
}

# /usr/bin/waitforkey liefert "<keycode> 1" beim Druecken und "<keycode> 0" beim Loslassen!
# Ohne Filter loest 1 Tastendruck zweimal aus (Druecken -> Fact, Loslassen -> sofort zurueck zum Wetter).
listen_for_keydown() {
    while true; do
        EV=$(/usr/bin/waitforkey 2>/dev/null || true)
        [ -z "$EV" ] && return 1
        set -- $EV
        if [ "${2:-}" = "1" ]; then
            touch "$KEY_FLAG"
            return 0
        fi
    done
}

wifi_start_stack() {
    # Kindle 3 (luigi) hat kein modprobe, sondern /etc/init.d/pre-wifid
    # (laedt ar6000 per loadAR6000.sh inkl. EEPROM/MAC und startet wpa_supplicant sauber!)
    if [ -x /etc/init.d/pre-wifid ]; then
        /etc/init.d/pre-wifid start >/dev/null 2>&1 || true
    elif [ -x /etc/init.d/wifi ]; then
        /etc/init.d/wifi >/dev/null 2>&1 || true
        [ -x /etc/init.d/wpa_supplicant ] && /etc/init.d/wpa_supplicant start >/dev/null 2>&1 || true
    fi
    if [ -x /etc/init.d/wifid ]; then
        /etc/init.d/wifid start >/dev/null 2>&1 || true
    fi
    sleep 3
    if [ -x /usr/bin/lipc-set-prop ]; then
        /usr/bin/lipc-set-prop -i com.lab126.wifid enable 1 >/dev/null 2>&1 || true
        /usr/bin/lipc-set-prop -s com.lab126.cmd ensureConnection "wifi" >/dev/null 2>&1 || true
    fi
}

wifi_stop_stack() {
    ifconfig wlan0 down 2>/dev/null || true
    if [ -x /etc/init.d/wifid ]; then
        /etc/init.d/wifid stop >/dev/null 2>&1 || true
    fi
    if [ -x /etc/init.d/pre-wifid ]; then
        /etc/init.d/pre-wifid stop >/dev/null 2>&1 || true
    else
        [ -x /etc/init.d/wpa_supplicant ] && /etc/init.d/wpa_supplicant stop >/dev/null 2>&1 || true
        [ -x /etc/init.d/wifi ] && /etc/init.d/wifi stop >/dev/null 2>&1 || true
    fi
    rmmod ar6000 2>/dev/null || true
}

wifi_on() {
    wan_off
    if ! lsmod 2>/dev/null | grep -q '^ar6000 '; then
        wifi_start_stack
    else
        if [ -x /usr/bin/lipc-set-prop ]; then
            /usr/bin/lipc-set-prop -i com.lab126.wifid enable 1 >/dev/null 2>&1 || true
            /usr/bin/lipc-set-prop -s com.lab126.cmd ensureConnection "wifi" >/dev/null 2>&1 || true
        fi
    fi

    i=0
    GOT_IP=0
    while [ "$i" -lt "$WIFI_TIMEOUT" ]; do
        if [ "$i" -eq 30 ] || [ "$i" -eq 65 ]; then
            log "WLAN noch ohne IP nach ${i}s - sauberer Neustart via pre-wifid"
            wifi_stop_stack
            sleep 2
            wifi_start_stack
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

    # 2. Default-Gateway ueber wlan0 sicherstellen!
    #    Wenn usbnet/auto (usb0) aktiv ist, setzt Amazons cmd oft keine Default-Route fuer wlan0
    #    -> fuehrt sonst zu "wget: cannot connect to remote host: Network is unreachable"!
    GW="${IP%.*}.1"
    if ! route -n 2>/dev/null | grep '^0\.0\.0\.0 ' | grep -q 'wlan0'; then
        route add default gw "$GW" dev wlan0 2>/dev/null || true
        log "Default-Route ueber wlan0 (${GW}) gesetzt"
    fi

    # 3. DNS pruefen & reparieren:
    #    Wichtig: usbnet/auto schreibt oft "nameserver 192.168.2.1" (Mac ohne DNS-Server)
    #    in /etc/resolv.conf -> fuehrt sonst zu "wget: bad address"!
    j=0
    while [ "$j" -lt 4 ]; do
        if grep -q '^nameserver ' /etc/resolv.conf 2>/dev/null && ! grep -q '^nameserver 192\.168\.2\.' /etc/resolv.conf 2>/dev/null && ! grep -q '^nameserver 192\.168\.15\.' /etc/resolv.conf 2>/dev/null; then
            break
        fi
        sleep 1
        j=$((j + 1))
    done

    if ! grep -q '^nameserver ' /etc/resolv.conf 2>/dev/null || grep -q '^nameserver 192\.168\.2\.' /etc/resolv.conf 2>/dev/null || grep -q '^nameserver 192\.168\.15\.' /etc/resolv.conf 2>/dev/null; then
        if [ -s "$RESOLV_BAK" ] && ! grep -q '^nameserver 192\.168\.2\.' "$RESOLV_BAK" 2>/dev/null; then
            cp "$RESOLV_BAK" /etc/resolv.conf 2>/dev/null || true
            log "DNS aus Backup wiederhergestellt"
        else
            printf 'nameserver %s\nnameserver 1.1.1.1\nnameserver 8.8.8.8\n' "$GW" > /etc/resolv.conf 2>/dev/null || true
            log "DNS auf Router (${GW}) + Fallback gesetzt"
        fi
    fi

    # 3. Kurz pruefen ob Namensaufloesung fuer den Server klappt; falls nicht, Router+Cloudflare/Google DNS erzwingen
    DNS_OK=0
    k=0
    while [ "$k" -lt 6 ]; do
        if ping -c 1 -W 2 wetter.thomas-prenner.at >/dev/null 2>&1; then
            DNS_OK=1
            break
        fi
        if [ "$k" -eq 2 ]; then
            printf 'nameserver %s\nnameserver 1.1.1.1\nnameserver 8.8.8.8\n' "$GW" > /etc/resolv.conf 2>/dev/null || true
            log "DNS-Fallback aktiviert (${GW}, 1.1.1.1)"
        fi
        sleep 1
        k=$((k + 1))
    done

    return 0
}

wifi_off() {
    # Kindle 3: wifid + wpa_supplicant + ar6000 sauber via pre-wifid entladen
    # (ar6000 blockiert sonst "echo mem > /sys/power/state" mit -16 EBUSY)
    wifi_stop_stack
    i=0
    while [ "$i" -lt 6 ]; do
        if ! lsmod 2>/dev/null | grep -q '^ar6000 '; then
            break
        fi
        sleep 1
        rmmod ar6000 2>/dev/null || true
        i=$((i + 1))
    done
    wan_off
    if lsmod 2>/dev/null | grep -q '^ar6000 '; then
        log "Warnung: ar6000 konnte nicht entladen werden"
    else
        log "WLAN/ar6000 sauber entladen"
    fi
}

check_battery() {
    BATT_RAW=""
    BATT_MAH=""
    if [ -x /usr/bin/gasgauge-info ]; then
        BATT_RAW=$(/usr/bin/gasgauge-info -s 2>/dev/null || true)
        BATT_MAH=$(/usr/bin/gasgauge-info -m 2>/dev/null || true)
    elif [ -r /sys/devices/system/luigi_battery/luigi_battery0/battery_capacity ]; then
        BATT_RAW=$(cat /sys/devices/system/luigi_battery/luigi_battery0/battery_capacity 2>/dev/null || true)
    fi
    BATT_NUM=$(printf '%s' "$BATT_RAW" | tr -dc '0-9')
    if [ -n "$BATT_NUM" ]; then
        if [ -n "$BATT_MAH" ]; then
            log "Akku: ${BATT_NUM}% (${BATT_MAH})"
        else
            log "Akku: ${BATT_NUM}%"
        fi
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
    T_DEADLINE=$(($(date '+%s') + SEC))
    sync
    sleep 2

    if [ -w /sys/devices/platform/mxc_rtc.0/wakeup_enable ]; then
        QUICK_FAILS=0
        USB_LOGGED=0
        while true; do
            if [ -f "$STOP_FILE" ]; then
                return 0
            fi

            NOW_TS=$(date '+%s')
            REMAIN=$((T_DEADLINE - NOW_TS))
            if [ "$REMAIN" -le 5 ]; then
                return 0
            fi

            # USB-Host (Mac/PC) angeschlossen? Deep-Sleep pausieren, damit ssh kindle sofort klappt!
            # Gleichzeitig auf Tastendruck horchen, damit man auch am Kabel blaettern testen kann.
            if is_usb_connected; then
                if [ "$USB_LOGGED" -eq 0 ]; then
                    log "USB verbunden - pausiere Deep-Sleep (SSH erreichbar)"
                    USB_LOGGED=1
                fi
                WAIT_USB=10
                [ "$WAIT_USB" -gt "$REMAIN" ] && WAIT_USB="$REMAIN"
                if [ -x /usr/bin/waitforkey ]; then
                    rm -f "$KEY_FLAG"
                    listen_for_keydown &
                    KEY_PID=$!
                    U_ELAPSED=0
                    while [ "$U_ELAPSED" -lt "$WAIT_USB" ]; do
                        if [ -f "$STOP_FILE" ] || [ -f "$KEY_FLAG" ] || ! is_usb_connected; then
                            break
                        fi
                        sleep 1
                        U_ELAPSED=$((U_ELAPSED + 1))
                    done
                    killall waitforkey 2>/dev/null || true
                    kill "$KEY_PID" 2>/dev/null || true
                    wait "$KEY_PID" 2>/dev/null || true
                    if [ -f "$KEY_FLAG" ]; then
                        rm -f "$KEY_FLAG"
                        log "Tastendruck erkannt (USB aktiv)"
                        toggle_page
                        # Kurzes Entprellen, damit das Loslassen der Taste ignoriert wird
                        sleep 1
                    fi
                else
                    sleep "$WAIT_USB"
                fi
                continue
            fi

            if [ "$USB_LOGGED" -eq 1 ]; then
                log "USB getrennt - gehe wieder in Deep-Sleep"
                USB_LOGGED=0
                QUICK_FAILS=0
            fi

            # Hintergrund-Tastenlauscher fuer Blaettertasten/Tastatur starten (nur Key-Down = 1)
            KEY_PID=""
            rm -f "$KEY_FLAG"
            if [ -x /usr/bin/waitforkey ]; then
                listen_for_keydown &
                KEY_PID=$!
            fi

            log "Deep-Sleep per mxc_rtc.0 fuer ${REMAIN}s"
            T_TRY=$(date '+%s')
            echo 0 > /sys/devices/platform/mxc_rtc.0/wakeup_enable 2>/dev/null || true
            echo "$REMAIN" > /sys/devices/platform/mxc_rtc.0/wakeup_enable 2>/dev/null || true
            { echo mem > /sys/power/state; } 2>> "$LOG_FILE" || true
            T_WAKE=$(date '+%s')
            SLEPT=$((T_WAKE - T_TRY))
            REMAIN_AFTER=$((T_DEADLINE - T_WAKE))

            # Kurz (1s) warten, damit waitforkey ein eventuelles Tasten-Event verarbeiten kann
            sleep 1
            if [ -n "$KEY_PID" ]; then
                killall waitforkey 2>/dev/null || true
                kill "$KEY_PID" 2>/dev/null || true
                wait "$KEY_PID" 2>/dev/null || true
            fi

            log "Nach Suspend aufgewacht (geschlafen: ${SLEPT}s, Rest: ${REMAIN_AFTER}s)"

            if [ -f "$STOP_FILE" ] || [ "$REMAIN_AFTER" -le 5 ]; then
                rm -f "$KEY_FLAG"
                return 0
            fi

            # Falls durch Anstecken des USB-Kabels geweckt -> nicht blaettern, sondern oben USB-Pause nutzen
            if is_usb_connected; then
                rm -f "$KEY_FLAG"
                continue
            fi

            # Tastendruck (waitforkey) ODER Power-Schalter (echter vorzeitiger Wake nach >= 3s Schlaf) -> Seite wechseln!
            if [ -f "$KEY_FLAG" ] || [ "$SLEPT" -ge 3 ]; then
                rm -f "$KEY_FLAG"
                QUICK_FAILS=0
                log "Weck-Tastendruck erkannt - schalte Seite um"
                toggle_page
                sleep 1
                continue
            fi

            # Sonst: Suspend brach nach <3s ab (z. B. Bus noch nicht ruhig) -> NICHT blaettern, bald erneut schlafen
            QUICK_FAILS=$((QUICK_FAILS + 1))
            wan_off
            if [ "$QUICK_FAILS" -le 4 ]; then
                WAIT_CHUNK=6
            else
                WAIT_CHUNK=60
            fi
            [ "$WAIT_CHUNK" -gt "$REMAIN_AFTER" ] && WAIT_CHUNK="$REMAIN_AFTER"
            sleep "$WAIT_CHUNK"
        done
    fi

    # Fallback ohne mxc_rtc.0
    log "Kein mxc_rtc.0-Interface gefunden - normaler sleep fuer ${SEC}s"
    sleep "$SEC"
}

run_cycle() {
    log "Starte Update-Zyklus"
    if wifi_on; then
        if grep -q '^nameserver ' /etc/resolv.conf 2>/dev/null && ! grep -q '^nameserver 192\.168\.2\.' /etc/resolv.conf 2>/dev/null; then
            cp /etc/resolv.conf "$RESOLV_BAK" 2>/dev/null || true
        fi
        if "$UPDATE_SCRIPT" --force >> "$LOG_FILE" 2>&1; then
            log "Wetterbild erfolgreich aktualisiert"
            CURRENT_PAGE="wetter"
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
# Falls bereits eine aeltere Instanz laeuft, diese inkl. waitforkey zuerst sauber beenden
killall waitforkey 2>/dev/null || true
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$OLD_PID" ] && [ "$OLD_PID" != "$$" ]; then
        kill "$OLD_PID" 2>/dev/null || true
        sleep 1
    fi
fi
echo "$$" > "$PID_FILE"

rm -f "$STOP_FILE" "$KEY_FLAG"
log "=== weather-daemon gestartet (PID=$$, TEST_MODE=${TEST_MODE}) ==="

# Amazon-Oberflaeche, Power-Daemon & 3G-Modem stoppen
/etc/init.d/framework stop >/dev/null 2>&1 || true
/etc/init.d/powerd stop >/dev/null 2>&1 || true
wan_off
# Falls framework stop den Screen geleert hat, sofort das letzte lokale Bild zeigen,
# damit das Display waehrend des ersten WLAN-Verbindens nicht weiss bleibt
if [ -s "$WEATHER_IMG" ]; then
    eips -g "$WEATHER_IMG" >/dev/null 2>&1 || true
fi
sleep 1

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
