# KindleWetter (Kindle Keyboard 3 · Open-Meteo)

Generiert alle 30 Minuten per GitHub Actions ein kontrastreiches 600×800-Graustufen-Wetterbild (`output/wetter.png`) über **Open-Meteo** (kostenlos, ohne API-Key), lädt es per FTP/FTPS auf deinen Webspace hoch und zeigt es auf einem alten **Kindle Keyboard (Kindle 3)** über `eips` an.

## Projektstruktur

- `generate_weather.py` – Ruft Open-Meteo ab (inkl. WMO-Wettercodes, gefühlter Temperatur, Taupunkt, Luftdruck, Böen, Regenwahrscheinlichkeit und Sonnenauf-/untergang) und rendert `output/wetter.png` (600×800, 8-Bit-Graustufen-PNG für `eips -g`).
- `upload_ftp.py` – Lädt `output/wetter.png` atomar per FTPS/FTP auf deinen Webspace.
- `.github/workflows/weather.yml` – GitHub-Actions-Workflow (Cron alle 30 Minuten + manueller Start).
- `kindle/update-weather.sh` – Einzelabruf-Skript für den Kindle Keyboard (`wget` über HTTP + `eips -g`, inkl. Nachtruhe 00:00–05:00).
- `kindle/weather-daemon.sh` – Stromsparender **Deep-Sleep-Daemon (`rtcwake` / Suspend-to-RAM)** für mehrwöchigen Akkubetrieb (WLAN nur kurz beim Abruf an, Updates um `:02`/`:32`, schläft 23:32–05:02 komplett durch).

---

## 1. Lokal testen

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Echte Live-Daten von Open-Meteo abrufen (kein API-Key nötig):
python generate_weather.py

# Offline-Vorschau mit Demo-Daten:
python generate_weather.py --demo
```

---

## 2. GitHub Secrets einrichten

Für Open-Meteo brauchst du **keinen API-Key**. Lege im GitHub-Repository unter **Settings → Secrets and variables → Actions** nur deine FTP-Zugangsdaten an:

| Secret | Beschreibung | Beispiel |
| --- | --- | --- |
| `FTP_HOST` | FTP-Server deines Webspaces | `ftp.deine-domain.tld` |
| `FTP_PORT` | Port (optional, Standard `21`) | `21` |
| `FTP_USER` | FTP-Benutzername | `user123` |
| `FTP_PASS` | FTP-Passwort | `...` |
| `FTP_DIR` | Zielverzeichnis auf dem Webspace | `/wetter` |
| `FTP_FILENAME` | Zieldateiname (optional, Standard `wetter.png`) | `wetter.png` |
| `FTP_USE_TLS` | `true` für FTPS (Standard), `false` für plain FTP | `true` |

Standort (`CITY`, `LAT`, `LON`, `TIMEZONE`), Zeitschritt (`HOURLY_STEP`) und optionales Wettermodell (`WEATHER_MODEL`, Standard `best_match` – nutzt in Mitteleuropa automatisch DWD ICON-D2/ICON-EU) stehen direkt in `.github/workflows/weather.yml`.

Anschließend im Tab **Actions** den Workflow **Kindle Wetterbild aktualisieren** über **Run workflow** starten. Optional können zusätzlich `GEMINI_API_KEY` (oder `OPENAI_API_KEY`) sowie `MORNING_PREFIX` als Secrets hinterlegt werden, um morgens (05:00–08:00 Uhr) eine personalisierte Begrüßung samt Tages-Erklärtext und Guter Nachricht mit QR-Code zu erzeugen.

---

## 3. Webspace: HTTP für `wetter.png` freigeben

Der Kindle Keyboard (Firmware 3.x) unterstützt kein modernes TLS 1.2/1.3. Falls dein Webspace alles automatisch auf HTTPS umleitet, richte für die einzelne Datei eine HTTP-Ausnahme ein, z. B. in der `.htaccess` (Apache):

```apache
RewriteEngine On
RewriteCond %{HTTPS} !=on
RewriteCond %{REQUEST_URI} !^/wetter/wetter\.png$
RewriteRule ^ https://%{HTTP_HOST}%{REQUEST_URI} [L,R=301]
```

---

## 4. Kindle Keyboard einrichten

Voraussetzung: Jailbreak + USBNetwork/SSH auf dem Kindle Keyboard.

1. Beide Skripte (`kindle/update-weather.sh` und `kindle/weather-daemon.sh`) auf den Kindle nach `/mnt/us/wetter/` kopieren und ausführbar machen:
   ```sh
   chmod +x /mnt/us/wetter/update-weather.sh /mnt/us/wetter/weather-daemon.sh
   ```
2. **Variante A – Stromsparender Akkubetrieb mit `rtcwake` (empfohlen):**
   - Erst mit 30-Sekunden-Test prüfen, ob dein Kindle per RTC sauber wieder aufwacht:
     ```sh
     /mnt/us/wetter/weather-daemon.sh --test
     ```
     *(Zeigt das Bild an, schaltet WLAN aus, schläft 30 Sekunden per RTC und holt das Bild erneut. Im Log `/mnt/us/wetter/weather.log` siehst du genau, welches RTC-Interface verwendet wurde.)*
   - Wenn der Test klappt, im Hintergrund starten (danach 2 Sekunden warten, `exit` tippen und das USB-Kabel abziehen):
     ```sh
     (trap '' HUP; /mnt/us/wetter/weather-daemon.sh) </dev/null >/dev/null 2>&1 &
     ```
   - Der Kindle aktualisiert nun jeweils um **`:02` und `:32`** (2 Minuten nach dem GitHub-Actions-Lauf), schaltet dazwischen WLAN ab und geht in Deep-Sleep. Nach **23:32** schläft er bis **05:02** durch. Unter 10 % Akku erscheint unten eine Lade-Warnung.
   - **Beenden:** `touch /mnt/us/wetter/STOP` oder Kindle neu starten (Power-Schalter 15 Sekunden halten).

3. **Variante B – Dauerbetrieb am USB-Netzteil (mit Cronjob):**
   - `/etc/crontab/root` bearbeiten (`mntroot rw` vorher, `mntroot ro` danach — läuft von 05:00 bis 23:30 Uhr, Nachtruhe 00:00–05:00):
     ```cron
     */30 5-23 * * * /mnt/us/wetter/update-weather.sh
     ```
   - Danach Cron neu starten: `/etc/init.d/cron restart`.
