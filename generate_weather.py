from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont

try:
    import qrcode
except ImportError:
    qrcode = None

WIDTH, HEIGHT = 600, 800
OUTPUT_PATH = Path("output/wetter.png")

OPEN_METEO_ENDPOINT = "https://api.open-meteo.com/v1/forecast"
WEATHER_MODEL = os.getenv("WEATHER_MODEL", "geosphere_seamless").strip()
HOURLY_STEP = max(1, int(os.getenv("HOURLY_STEP", "2")))

CITY = os.getenv("CITY", "Wien Mariahilf")
LAT = float(os.getenv("LAT", "48.1955"))
LON = float(os.getenv("LON", "16.3490"))
TIMEZONE = os.getenv("TIMEZONE", "Europe/Vienna")

# Personalisierte Morgennachricht (wird zwischen 04:50 und 07:50 gerendert,
# damit die Kindle-Updates von 05:02 bis 07:32 den Text anzeigen und ab 08:02 wieder normal sind)
MORNING_PREFIX = (os.getenv("MORNING_PREFIX") or "Guten Morgen!").strip()
MORNING_MESSAGE = os.getenv("MORNING_MESSAGE", "").strip()
MORNING_START = os.getenv("MORNING_START", "04:50")
MORNING_END = os.getenv("MORNING_END", "07:50")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip()
BACKUP_NEWS_FEED = os.getenv("BACKUP_NEWS_FEED", "https://rss.orf.at/science.xml").strip()

FONT_REG_CANDIDATES = [
    os.getenv("FONT_REG", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]
FONT_BOLD_CANDIDATES = [
    os.getenv("FONT_BOLD", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]

WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
WEEKDAYS_SHORT = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
COMPASS = ["N", "NO", "O", "SO", "S", "SW", "W", "NW"]

WMO_CODES: dict[int, tuple[str, str]] = {
    0: ("clear", "Klar"),
    1: ("partly", "Überw. klar"),
    2: ("partly", "Teils bewölkt"),
    3: ("cloudy", "Bedeckt"),
    45: ("fog", "Nebel"),
    48: ("fog", "Raureifnebel"),
    51: ("rain", "Leichter Niesel"),
    53: ("rain", "Nieselregen"),
    55: ("rain", "Starker Niesel"),
    56: ("rain", "Gefr. Niesel"),
    57: ("rain", "Gefr. Niesel"),
    61: ("rain", "Leichter Regen"),
    63: ("rain", "Regen"),
    65: ("heavy_rain", "Starker Regen"),
    66: ("rain", "Gefr. Regen"),
    67: ("heavy_rain", "Gefr. Regen"),
    71: ("snow", "Leichter Schnee"),
    73: ("snow", "Schneefall"),
    75: ("snow", "Starker Schnee"),
    77: ("snow", "Schneegriesel"),
    80: ("rain", "Regenschauer"),
    81: ("rain", "Schauer"),
    82: ("heavy_rain", "Starke Schauer"),
    85: ("snow", "Schneeschauer"),
    86: ("snow", "St. Schneeschauer"),
    95: ("storm", "Gewitter"),
    96: ("storm", "Gewitter/Hagel"),
    99: ("storm", "St. Gewitter"),
}


def _resolve_font_path(bold: bool) -> str | None:
    candidates = FONT_BOLD_CANDIDATES if bold else FONT_REG_CANDIDATES
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_path = _resolve_font_path(bold)
    if font_path:
        return ImageFont.truetype(font_path, size)
    return ImageFont.load_default()


def fetch_weather() -> dict:
    params: dict[str, object] = {
        "latitude": LAT,
        "longitude": LON,
        "timezone": TIMEZONE,
        "forecast_days": 5,
        "wind_speed_unit": "kmh",
        "current": ",".join(
            [
                "temperature_2m",
                "relative_humidity_2m",
                "apparent_temperature",
                "dew_point_2m",
                "precipitation",
                "weather_code",
                "cloud_cover",
                "pressure_msl",
                "wind_speed_10m",
                "wind_direction_10m",
                "wind_gusts_10m",
                "is_day",
            ]
        ),
        "hourly": ",".join(
            [
                "temperature_2m",
                "precipitation_probability",
                "precipitation",
                "weather_code",
                "wind_speed_10m",
                "wind_direction_10m",
                "cloud_cover",
                "is_day",
            ]
        ),
        "daily": ",".join(
            [
                "weather_code",
                "temperature_2m_max",
                "temperature_2m_min",
                "sunrise",
                "sunset",
                "precipitation_sum",
                "precipitation_probability_max",
            ]
        ),
    }
    if WEATHER_MODEL and WEATHER_MODEL != "best_match":
        params["models"] = WEATHER_MODEL

    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            resp = requests.get(OPEN_METEO_ENDPOINT, params=params, timeout=30)
            if resp.ok:
                return resp.json()
            print(f"Open-Meteo API Fehler {resp.status_code} (Versuch {attempt}/3): {resp.text}", file=sys.stderr)
            resp.raise_for_status()
        except requests.RequestException as exc:
            last_err = exc
            if attempt < 3:
                wait_s = attempt * 4
                print(f"Open-Meteo Versuch {attempt}/3 fehlgeschlagen ({exc}) – warte {wait_s}s...", file=sys.stderr)
                time.sleep(wait_s)
    assert last_err is not None
    raise last_err


def build_demo_data(tz: ZoneInfo) -> dict:
    """Erzeugt realistische Beispieldaten im Open-Meteo-Format für lokale Tests."""
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    hourly_times = []
    hourly_temps = []
    hourly_probs = []
    hourly_precips = []
    hourly_codes = []
    hourly_winds = []
    hourly_dirs = []
    hourly_clouds = []
    hourly_is_day = []

    for h in range(48):
        dt = now + timedelta(hours=h)
        hourly_times.append(dt.strftime("%Y-%m-%dT%H:%M"))
        diurnal = math.sin((dt.hour - 9) / 24.0 * 2 * math.pi)
        hourly_temps.append(round(8.5 + 4.5 * diurnal, 1))
        rainy = h in (6, 7, 8, 20, 21)
        hourly_probs.append(70 if rainy else (15 if h % 5 == 0 else 5))
        hourly_precips.append(1.4 if rainy else 0.0)
        hourly_codes.append(61 if rainy else (2 if 2 <= h % 6 <= 4 else 1))
        hourly_winds.append(round(14.0 + 5.0 * math.sin(h * 0.35), 1))
        hourly_dirs.append((300 + h * 7) % 360)
        hourly_clouds.append(85 if rainy else 35)
        hourly_is_day.append(1 if 7 <= dt.hour <= 17 else 0)

    daily_times = []
    daily_codes = [2, 61, 3, 1, 0]
    daily_tmax = [12.0, 9.5, 8.0, 11.2, 13.4]
    daily_tmin = [3.5, 4.0, 1.5, 2.0, 4.1]
    daily_sunrises = []
    daily_sunsets = []
    daily_psum = [0.6, 5.4, 0.2, 0.0, 0.0]
    daily_pprob = [30, 80, 20, 10, 5]

    for d in range(5):
        day = (now + timedelta(days=d)).date()
        daily_times.append(day.isoformat())
        daily_sunrises.append(f"{day.isoformat()}T07:42")
        daily_sunsets.append(f"{day.isoformat()}T16:04")

    return {
        "current": {
            "time": now.strftime("%Y-%m-%dT%H:%M"),
            "temperature_2m": 9.4,
            "relative_humidity_2m": 64,
            "apparent_temperature": 7.6,
            "dew_point_2m": 3.1,
            "precipitation": 0.0,
            "weather_code": 2,
            "cloud_cover": 42,
            "pressure_msl": 1016.4,
            "wind_speed_10m": 16.2,
            "wind_direction_10m": 310,
            "wind_gusts_10m": 27.5,
            "is_day": 1 if 7 <= now.hour <= 17 else 0,
        },
        "hourly": {
            "time": hourly_times,
            "temperature_2m": hourly_temps,
            "precipitation_probability": hourly_probs,
            "precipitation": hourly_precips,
            "weather_code": hourly_codes,
            "wind_speed_10m": hourly_winds,
            "wind_direction_10m": hourly_dirs,
            "cloud_cover": hourly_clouds,
            "is_day": hourly_is_day,
        },
        "daily": {
            "time": daily_times,
            "weather_code": daily_codes,
            "temperature_2m_max": daily_tmax,
            "temperature_2m_min": daily_tmin,
            "sunrise": daily_sunrises,
            "sunset": daily_sunsets,
            "precipitation_sum": daily_psum,
            "precipitation_probability_max": daily_pprob,
        },
    }


def num(val: object, default: float = 0.0) -> float:
    if val is None:
        return default
    return float(val)


def compass_from_deg(deg: float | None, speed_kmh: float) -> str:
    if speed_kmh < 0.5 or deg is None:
        return "Still"
    idx = int(((deg % 360.0) + 22.5) // 45) % 8
    return COMPASS[idx]


def decode_wmo(code: int | None) -> tuple[str, str]:
    if code is None:
        return ("cloudy", "Unbekannt")
    return WMO_CODES.get(int(code), ("cloudy", "Wechselhaft"))


def fmt_mm(val: float) -> str:
    if val < 0.05:
        return "0 mm"
    return f"{val:.1f}".replace(".", ",") + " mm"


def fmt_hhmm(iso_str: str | None) -> str:
    if not iso_str or "T" not in iso_str:
        return "--:--"
    return iso_str.split("T", 1)[1][:5]


def parse_local_dt(iso_str: str, tz: ZoneInfo) -> datetime:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _hhmm_to_minutes(hhmm: str, default: int) -> int:
    try:
        h_str, m_str = hhmm.strip().split(":", 1)
        return int(h_str) * 60 + int(m_str)
    except (ValueError, AttributeError):
        return default


def is_morning_window(now: datetime) -> bool:
    start_m = _hhmm_to_minutes(MORNING_START, 4 * 60 + 50)
    end_m = _hhmm_to_minutes(MORNING_END, 7 * 60 + 50)
    cur_m = now.hour * 60 + now.minute
    return start_m <= cur_m < end_m


def _clean_text(text: str, max_len: int = 120) -> str:
    cleaned = html.unescape(text)
    cleaned = " ".join(cleaned.replace("\n", " ").replace("*", "").replace('"', "").replace("„", "").replace("“", "").split())
    # Emojis / Symbole / Variation-Selectors entfernen (werden in DejaVuSans auf E-Ink unsauber)
    cleaned = "".join(ch for ch in cleaned if ord(ch) < 0x2600 and ord(ch) not in (0xFE0E, 0xFE0F))
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > max_len:
        cut = cleaned[: max_len - 3].rsplit(" ", 1)[0]
        cleaned = cut.rstrip(",;:-") + "…"
    return cleaned


def _sanitize_greeting(text: str) -> str:
    cleaned = _clean_text(text, max_len=135)
    if MORNING_PREFIX and not cleaned.lower().startswith(MORNING_PREFIX.lower()):
        cleaned = f"{MORNING_PREFIX} {cleaned}".strip()
    return _clean_text(cleaned, max_len=135)


def _resolve_clean_url(uri: str) -> str:
    """Löst Google-Grounding-Redirects auf die echte Artikel-URL auf und entfernt Tracking-Parameter."""
    url = uri.strip()
    if "vertexaisearch.cloud.google.com/grounding-api-redirect" in url:
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 KindleWetter/1.0"},
                allow_redirects=True,
                stream=True,
                timeout=8,
            )
            if resp.url and resp.url.startswith(("http://", "https://")):
                url = resp.url.strip()
            resp.close()
        except Exception:
            pass
    # UTM-/Tracking-Query-Parameter entfernen, damit der QR-Code schön grob & scanbar bleibt
    if "?" in url and any(k in url for k in ("utm_", "fbclid", "gclid")):
        url = url.split("?", 1)[0]
    return url


def fetch_web_good_news_via_gemini(now: datetime) -> tuple[str | None, str | None]:
    """Sucht per Gemini Live-Google-Search selbstständig eine echte positive Tagesmeldung inkl. Quellen-URL."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        return None, None

    today_str = now.strftime("%d.%m.%Y")
    yesterday_str = (now - timedelta(days=1)).strftime("%d.%m.%Y")
    prompt = (
        f"Nutze unbedingt die Google-Suche und finde EINE echte, tagesaktuelle, rundum positive und erfreuliche Nachricht "
        f"von heute ({today_str}) oder gestern ({yesterday_str}) aus Wissenschaft, Medizin, Naturschutz, Kultur oder Gesellschaft "
        f"(bevorzugt aus Österreich/Europa oder international). "
        f"Wichtig: Der gesamte Artikel muss eine eindeutig positive Meldung sein – wähle KEINE negativen oder kontroversen Artikel "
        f"mit nur einem positiven Nebensatz. "
        f"Fasse die gute Nachricht in genau EINEM kurzen, positiven deutschen Satz zusammen "
        f"(max. 68 Zeichen, OHNE Datum im Satz, echte deutsche Umlaute ä/ö/ü/ß, KEINE Emojis, KEIN Präfix wie 'Gute Nachricht:', KEIN Markdown)."
    )

    for _attempt in range(2):
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
            resp = requests.post(
                url,
                params={"key": gemini_key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "tools": [{"google_search": {}}],
                    "generationConfig": {"temperature": 0.5, "maxOutputTokens": 260},
                },
                timeout=25,
            )
            if not resp.ok:
                print(f"Gemini Google-Search Hinweis ({resp.status_code}): nutze Backup-Feed", file=sys.stderr)
                return None, None

            data = resp.json()
            cand = data["candidates"][0]
            parts = cand.get("content", {}).get("parts", [])
            raw_text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            if not raw_text:
                continue

            news_text = _clean_text(raw_text, max_len=105)
            for prefix in ("Gute Nachricht:", "Gute Nachrichten:"):
                if news_text.lower().startswith(prefix.lower()):
                    news_text = news_text[len(prefix) :].strip()

            chunks = cand.get("groundingMetadata", {}).get("groundingChunks", [])
            news_url: str | None = None
            for chunk in chunks:
                uri = (chunk.get("web", {}) or {}).get("uri", "").strip()
                if uri.startswith(("http://", "https://")):
                    resolved = _resolve_clean_url(uri)
                    if "vertexaisearch.cloud.google.com" not in resolved and len(resolved) <= 180:
                        news_url = resolved
                        break
            if news_url:
                return news_text, news_url
        except Exception as exc:
            print(f"Gemini Google-Search Fehler ({exc}): nutze Backup-Feed", file=sys.stderr)
            return None, None
    return None, None


def fetch_backup_news_headlines(demo: bool = False) -> list[tuple[str, str]]:
    """Stilles Backup (ORF Science RSS), falls Google Search einmal keine Quelle liefert."""
    if demo:
        return [
            ("Das menschliche Gehirn kann einen Roboter-Daumen fast sofort intuitiv steuern.", "https://science.orf.at/"),
        ]
    if not BACKUP_NEWS_FEED:
        return []
    try:
        resp = requests.get(BACKUP_NEWS_FEED, headers={"User-Agent": "Mozilla/5.0 KindleWetter/1.0"}, timeout=12)
        if not resp.ok:
            return []
        root = ET.fromstring(resp.content)
        items = root.findall(".//item") or root.findall(".//{http://purl.org/rss/1.0/}item")
        headlines: list[tuple[str, str]] = []
        for item in items[:10]:
            title = (item.findtext("title") or item.findtext("{http://purl.org/rss/1.0/}title") or "").strip()
            link = (item.findtext("link") or item.findtext("{http://purl.org/rss/1.0/}link") or "").strip()
            p = _clean_text(title, max_len=120)
            if len(p) >= 16 and link:
                headlines.append((p, link))
        return headlines[:6]
    except Exception as exc:
        print(f"Backup-News-Feed Fehler: {exc}", file=sys.stderr)
        return []


def summarize_day_periods(hourly_entries: list[dict], today_date) -> str:
    """Fasst den heutigen Tagesverlauf (Früh/Mittag/Nachmittag/Abend) für den Erklärtext zusammen."""
    today_h = [e for e in hourly_entries if e["dt"].date() == today_date]
    if not today_h:
        return "keine Stundendaten"

    periods = [
        ("Vormittag", [e for e in today_h if 6 <= e["dt"].hour < 12]),
        ("Nachmittag", [e for e in today_h if 12 <= e["dt"].hour < 18]),
        ("Abend", [e for e in today_h if 18 <= e["dt"].hour <= 23]),
    ]
    parts = []
    for label, slot in periods:
        if not slot:
            continue
        avg_t = round(sum(e["temp_c"] for e in slot) / len(slot))
        max_w = round(max(e["wind_kmh"] for e in slot))
        max_p = max((e["precip_prob"] or 0) for e in slot)
        sum_mm = sum(e["precip_mm"] for e in slot)
        rep = max(slot, key=lambda e: (e["precip_mm"], e["precip_prob"] or 0))
        parts.append(
            f"{label}: {rep['cond_text']}, ~{avg_t}°, Wind bis {max_w} km/h, "
            f"Regenwahrsch. {round(max_p)}% ({fmt_mm(sum_mm)})"
        )
    return "; ".join(parts)


def determine_umbrella_status(
    hourly_entries: list[dict], today_date, cond_key: str, daily_prob: float | None, daily_mm: float
) -> str:
    """Liefert 'ja', 'evtl' oder 'nein' fuer das Schirm-Badge."""
    today_h = [e for e in hourly_entries if e["dt"].date() == today_date]
    max_h_prob = max([(e["precip_prob"] or 0) for e in today_h], default=0)
    sum_h_mm = sum(e["precip_mm"] for e in today_h)
    eff_prob = max(max_h_prob, daily_prob or 0)
    eff_mm = max(sum_h_mm, daily_mm)

    if cond_key in ("rain", "heavy_rain", "storm") or eff_mm >= 1.2 or eff_prob >= 60:
        return "ja"
    if eff_mm >= 0.2 or eff_prob >= 30:
        return "evtl"
    return "nein"


def _fallback_outfit_advice(
    hourly_entries: list[dict],
    today_date,
    t_min: float,
    t_max: float,
    cur_feels: float,
    cur_wind: float,
    cur_gust: float,
    cond_key: str,
    umbrella: str,
) -> str:
    today_h = [e for e in hourly_entries if e["dt"].date() == today_date]
    max_wind = max([cur_wind] + [e["wind_kmh"] for e in today_h])
    windy = max_wind >= 22 or cur_gust >= 38
    temp_spread = t_max - t_min

    if t_max <= 3 or cur_feels <= 0:
        clothes = "Dicke Winterjacke, warmen Pullover, Schal und Haube anziehen – es ist richtig kalt draußen."
    elif t_max <= 9:
        clothes = "Warme Winterjacke und Pullover einplanen, bei frischem Wind lohnt sich auch ein Schal." if windy else "Warme Jacke und Pullover anziehen – es bleibt heute ziemlich frisch."
    elif t_max <= 15:
        if temp_spread >= 8:
            clothes = "Am besten Zwiebellook mit Übergangsjacke und Pullover: morgens frisch, nachmittags angenehm mild."
        elif windy:
            clothes = "Übergangsjacke oder winddichter Mantel mit Pullover – es wird mild, aber spürbar windig."
        else:
            clothes = "Übergangsjacke und leichtes Langarmshirt oder Pullover reichen heute gut aus."
    elif t_max <= 22:
        clothes = "Leichte Jacke oder Weste über dem Shirt genügt – ideal im Zwiebellook für zwischendurch."
    else:
        clothes = "Luftige Sommerkleidung anziehen, eine Sonnenbrille einpacken und genug trinken."

    wet_periods = []
    for label, h1, h2 in [("vormittags", 6, 12), ("nachmittags", 12, 18), ("abends", 18, 24)]:
        slot = [e for e in today_h if h1 <= e["dt"].hour < h2]
        if any(e["precip_mm"] >= 0.25 or (e["precip_prob"] or 0) >= 35 for e in slot):
            wet_periods.append(label)
    when = " und ".join(wet_periods[:2])

    if cond_key == "snow":
        rain_tip = "Es kann schneien – warme, rutschfeste Schuhe und eventuell einen Schirm mitnehmen."
    elif umbrella == "ja":
        when_part = f" besonders {when}" if when else ""
        rain_tip = f"Unbedingt einen Regenschirm und wasserfeste Schuhe einpacken – Regen ist{when_part} sehr wahrscheinlich."
    elif umbrella == "evtl":
        when_part = f" ({when})" if when else ""
        rain_tip = f"Einen kleinen Knirps sicherheitshalber einpacken – einzelne Tropfen{when_part} sind nicht ausgeschlossen."
    else:
        rain_tip = "Ein Regenschirm kann heute getrost zu Hause bleiben, es bleibt trocken."

    return _clean_text(f"{clothes} {rain_tip}", max_len=235)


def _fetch_llm_outfit_advice(
    now: datetime,
    cond_text: str,
    t_min: float,
    t_max: float,
    cur_feels: float,
    cur_wind: float,
    cur_gust: float,
    umbrella: str,
    period_summary: str,
) -> str | None:
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not gemini_key and not openai_key:
        return None

    weekday = WEEKDAYS[now.weekday()]
    umbrella_hint = {"ja": "Ja (Regen wahrscheinlich)", "evtl": "Eventuell (kleiner Schirm sinnvoll)", "nein": "Nein (bleibt trocken)"}[umbrella]
    prompt = (
        f"Schreibe einen kurzen, praktischen Kleidungs- und Regenschirm-Tipp auf Deutsch für heute ({weekday}) in {CITY}.\n"
        f"Wetterdaten: {cond_text}, {round(t_min)}° bis {round(t_max)}° (gefühlt aktuell {round(cur_feels)}°), "
        f"Wind {round(cur_wind)} km/h (Böen {round(cur_gust)} km/h). Schirm-Einschätzung: {umbrella_hint}.\n"
        f"Tagesverlauf: {period_summary}.\n"
        f"Regeln:\n"
        f"- 2 bis 3 klare, freundliche Sätze in der Du-Form (ca. 130 bis 190 Zeichen, vollständig abgeschlossen).\n"
        f"- Konkrete Kleidung nennen (z. B. Winterjacke, Schal, Zwiebellook, Übergangsjacke, feste Schuhe) "
        f"und klar sagen, ob und wann man einen Regenschirm einpacken sollte.\n"
        f"- Echte deutsche Umlaute (ä, ö, ü, ß), KEINE Emojis, KEINE Anführungszeichen, keine Stichpunkte."
    )

    try:
        if gemini_key:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
            resp = requests.post(
                url,
                params={"key": gemini_key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.65, "maxOutputTokens": 300},
                },
                timeout=15,
            )
            if resp.ok:
                data = resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                if text.strip():
                    return _clean_text(text, max_len=265)
            print(f"Gemini Outfit-Tipp Hinweis ({resp.status_code}): nutze Fallback", file=sys.stderr)

        if openai_key:
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {openai_key}"},
                json={
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.65,
                    "max_tokens": 200,
                },
                timeout=15,
            )
            if resp.ok:
                data = resp.json()
                text = data["choices"][0]["message"]["content"]
                if text.strip():
                    return _clean_text(text, max_len=265)
    except Exception as exc:
        print(f"LLM Outfit-Tipp Fehler ({exc}): nutze Fallback", file=sys.stderr)

    return None


def resolve_outfit_advice(
    now: datetime,
    hourly_entries: list[dict],
    cond_key: str,
    cond_text: str,
    t_min: float,
    t_max: float,
    cur_feels: float,
    cur_wind: float,
    cur_gust: float,
    umbrella: str,
    demo: bool = False,
) -> str:
    period_summary = summarize_day_periods(hourly_entries, now.date())
    if not demo:
        llm_tip = _fetch_llm_outfit_advice(
            now, cond_text, t_min, t_max, cur_feels, cur_wind, cur_gust, umbrella, period_summary
        )
        if llm_tip:
            return llm_tip
    return _fallback_outfit_advice(
        hourly_entries, now.date(), t_min, t_max, cur_feels, cur_wind, cur_gust, cond_key, umbrella
    )


def _parse_llm_morning_json(raw: str) -> tuple[str | None, str | None, str | None, int | None]:
    raw = raw.strip()
    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if match:
        try:
            obj = json.loads(match.group(0))
            greeting = obj.get("greeting")
            outfit = obj.get("outfit")
            news = obj.get("good_news")
            idx_raw = obj.get("news_index")
            idx = int(idx_raw) if idx_raw is not None else None
            g_clean = _sanitize_greeting(str(greeting)) if greeting else None
            o_clean = _clean_text(str(outfit), max_len=245) if outfit else None
            n_clean = _clean_text(str(news), max_len=115) if news else None
            return g_clean, o_clean, n_clean, idx
        except Exception:
            pass
    return _sanitize_greeting(raw), None, None, None


def _fetch_llm_morning_content(
    now: datetime,
    cond_text: str,
    t_min: float,
    t_max: float,
    cur_feels: float,
    cur_wind: float,
    cur_gust: float,
    umbrella: str,
    precip_prob: float | None,
    precip_mm: float,
    period_summary: str,
    headlines: list[tuple[str, str]],
) -> tuple[str | None, str | None, str | None, int | None]:
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not gemini_key and not openai_key:
        return None, None, None, None

    weekday = WEEKDAYS[now.weekday()]
    date_str = now.strftime("%d.%m.%Y")
    rain_info = f"{round(precip_prob)}% Regenwahrscheinlichkeit, {fmt_mm(precip_mm)}" if precip_prob is not None else fmt_mm(precip_mm)
    umbrella_hint = {"ja": "Ja", "evtl": "Eventuell", "nein": "Nein"}[umbrella]
    news_block = (
        "\n".join(f"[{i}] {h}" for i, (h, _) in enumerate(headlines[:6]))
        if headlines
        else "(keine aktuellen Schlagzeilen geladen)"
    )

    prompt = (
        f"Du erstellst drei kurze deutsche Texte für ein E-Ink-Morgendisplay in {CITY}.\n"
        f"Heute: {weekday}, {date_str}. Wetter: {cond_text}, {round(t_min)}° bis {round(t_max)}° (gefühlt {round(cur_feels)}°), "
        f"Wind {round(cur_wind)} km/h (Böen {round(cur_gust)} km/h), {rain_info}. Schirm: {umbrella_hint}.\n"
        f"Tagesverlauf: {period_summary}.\n"
        f"Aktuelle gute Nachrichten aus dem RSS-Feed:\n{news_block}\n\n"
        f"Antworte AUSSCHLIESSLICH als kompaktes JSON-Objekt mit genau vier Feldern:\n"
        f'{{"greeting": "...", "outfit": "...", "good_news": "...", "news_index": 0}}\n'
        f"Regeln:\n"
        f"1. greeting: Beginnt EXAKT mit '{MORNING_PREFIX} ', genau 1 warmer, positiver Satz in der Du-Form (40–65 Zeichen).\n"
        f"2. outfit: Konkreter Kleidungs- und Regenschirm-Tipp in der Du-Form in 2–3 kurzen, abgeschlossenen Sätzen "
        f"(120–185 Zeichen): was man anziehen sollte (z. B. Winterjacke, Schal, Zwiebellook, Schuhe) und ob/wann ein Regenschirm nötig ist.\n"
        f"3. good_news: Wähle die erfreulichste echte Schlagzeile aus der Liste oben, gib deren Nummer in news_index an "
        f"und übersetze/fasse sie in 1 klarem, positivem deutschem Satz zusammen (max. 74 Zeichen, OHNE Präfix 'Gute Nachricht:').\n"
        f"4. Echte deutsche Umlaute (ä, ö, ü, ß – niemals ae/oe/ue!), KEINE Emojis, KEIN Markdown."
    )

    try:
        if gemini_key:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
            resp = requests.post(
                url,
                params={"key": gemini_key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": 0.7,
                        "maxOutputTokens": 420,
                    },
                },
                timeout=15,
            )
            if resp.ok:
                data = resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                if text.strip():
                    return _parse_llm_morning_json(text)
            print(f"Gemini Hinweis ({resp.status_code}): nutze Fallback-Nachricht", file=sys.stderr)

        if openai_key:
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {openai_key}"},
                json={
                    "model": OPENAI_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.7,
                    "max_tokens": 300,
                },
                timeout=15,
            )
            if resp.ok:
                data = resp.json()
                text = data["choices"][0]["message"]["content"]
                if text.strip():
                    return _parse_llm_morning_json(text)
            print(f"OpenAI Hinweis ({resp.status_code}): nutze Fallback-Nachricht", file=sys.stderr)
    except Exception as exc:
        print(f"LLM-Abruf fehlgeschlagen ({exc}): nutze Fallback-Nachricht", file=sys.stderr)

    return None, None, None, None


def _fallback_morning_message(
    now: datetime, cond_key: str, t_max: float, precip_prob: float | None, precip_mm: float
) -> str:
    day_seed = now.timetuple().tm_yday
    wd = now.weekday()  # 0=Mo .. 6=So

    if cond_key in ("rain", "heavy_rain", "storm") or precip_mm >= 1.5 or (precip_prob is not None and precip_prob >= 65):
        pool = [
            "Schirm nicht vergessen – drinnen ist es dafür umso gemütlicher!",
            "Ein paar Regentropfen heute, mach es dir trotzdem richtig schön!",
            "Perfektes Wetter für heißen Kaffee und gute Laune!",
        ]
    elif cond_key == "snow":
        pool = [
            "Es schneit! Warm einpacken und den Winterzauber genießen.",
            "Schneeflocken draußen – hab einen gemütlichen, wunderbaren Tag!",
        ]
    elif cond_key == "clear":
        pool = [
            "Die Sonne lacht heute – hol dir eine Extraportion Licht und gute Laune!",
            "Strahlender Himmel heute! Perfekt für einen wunderbaren Tag.",
            "Sonnenschein in Wien – genieß jeden Moment heute!",
        ]
    elif t_max <= 4:
        pool = [
            "Frisch draußen heute – warm einpacken und gut in den Tag starten!",
            "Knackig kalt heute, aber mit warmem Kaffee wird es ein toller Tag!",
        ]
    elif wd == 4:
        pool = [
            "Endlich Freitag! Noch einmal durchstarten, dann wartet das Wochenende.",
            "Happy Friday – mach dir heute einen richtig entspannten Tag!",
        ]
    elif wd in (5, 6):
        pool = [
            "Wochenende! Lass es heute ganz entspannt angehen und genieß den Tag.",
            "Kein Stress heute – einfach den Morgen genießen und auftanken!",
            "Schönes Wochenende! Zeit für Kaffee, Ruhe und alles, was dir guttut.",
        ]
    elif wd == 0:
        pool = [
            "Auf eine richtig gute Woche – Schritt für Schritt und ganz entspannt!",
            "Neuer Montag, frischer Start – du machst das heute großartig!",
        ]
    else:
        pool = [
            "Schön, dass ein neuer Tag beginnt – mach ihn heute zu deinem!",
            "Einen wunderbaren Start in den Tag – heute wird richtig gut!",
            "Erstmal durchatmen, Kaffee genießen und lächelnd in den Tag starten!",
            "Hab heute einen leichten, sonnigen Tag – egal was die Wolken sagen!",
        ]

    msg = pool[day_seed % len(pool)]
    return _sanitize_greeting(f"{MORNING_PREFIX} {msg}")


def resolve_morning_content(
    now: datetime,
    hourly_entries: list[dict],
    cond_key: str,
    cond_text: str,
    t_min: float,
    t_max: float,
    cur_feels: float,
    cur_wind: float,
    cur_gust: float,
    umbrella: str,
    precip_prob: float | None,
    precip_mm: float,
    demo: bool = False,
    force: bool = False,
) -> tuple[str | None, str | None, str | None, str | None]:
    if not force and not is_morning_window(now):
        return None, None, None, None

    # 1. Primär: Selbstständige Websuche per Gemini Google-Search-Grounding (ohne externen Dienst)
    web_news, web_url = (None, None) if demo else fetch_web_good_news_via_gemini(now)
    headlines: list[tuple[str, str]] = []
    if not web_news:
        headlines = fetch_backup_news_headlines(demo=demo)

    fallback_news = headlines[0][0] if headlines else None
    fallback_url = headlines[0][1] if headlines else None
    period_summary = summarize_day_periods(hourly_entries, now.date())

    fixed_greeting: str | None = None
    if MORNING_MESSAGE:
        parts = [p.strip() for p in MORNING_MESSAGE.split("|") if p.strip()]
        if parts:
            fixed_greeting = _sanitize_greeting(parts[now.timetuple().tm_yday % len(parts)])

    llm_greeting, llm_outfit, llm_news, news_idx = (
        (None, None, None, None)
        if demo
        else _fetch_llm_morning_content(
            now,
            cond_text,
            t_min,
            t_max,
            cur_feels,
            cur_wind,
            cur_gust,
            umbrella,
            precip_prob,
            precip_mm,
            period_summary,
            headlines,
        )
    )

    greeting = fixed_greeting or llm_greeting or _fallback_morning_message(
        now, cond_key, t_max, precip_prob, precip_mm
    )
    outfit = llm_outfit or _fallback_outfit_advice(
        hourly_entries, now.date(), t_min, t_max, cur_feels, cur_wind, cur_gust, cond_key, umbrella
    )

    if web_news:
        good_news = web_news
        good_news_url = web_url
    else:
        good_news = llm_news or fallback_news
        if news_idx is not None and 0 <= news_idx < len(headlines):
            good_news_url = headlines[news_idx][1]
        else:
            good_news_url = fallback_url
    return greeting, outfit, good_news, good_news_url


def build_qr_image(url: str | None, max_px: int = 88) -> Image.Image | None:
    if not url or qrcode is None:
        return None
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=1,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    modules = qr.modules_count + 4  # inkl. 2 Module Ruhezone je Seite
    scale = max(2, max_px // modules)
    img = qr.make_image(fill_color="black", back_color="white").convert("L")
    target = modules * scale
    if target > max_px:
        target = max_px
    return img.resize((target, target), Image.Resampling.NEAREST)


def _text_width(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont
) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0])


def _truncate_line(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    force_ellipsis: bool = False,
) -> str:
    if not force_ellipsis and _text_width(draw, text, font) <= max_width:
        return text
    out = text.rstrip(" ,;:-.")
    while out and _text_width(draw, out + "…", font) > max_width:
        if " " in out:
            out = out.rsplit(" ", 1)[0].rstrip(" ,;:-.")
        else:
            out = out[:-1]
    return (out + "…") if out else "…"


def _wrap_words_strict(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int,
) -> tuple[list[str], bool]:
    """Bricht Text strikt auf max_width um. Gibt (lines, komplett_passend) zurück."""
    words = text.split()
    if not words:
        return [], True

    lines: list[str] = []
    current = ""
    overflow = False

    for i, word in enumerate(words):
        # Einzelnes überlanges Wort ggf. hart kürzen
        if _text_width(draw, word, font) > max_width:
            if current:
                lines.append(current)
                current = ""
                if len(lines) >= max_lines:
                    overflow = True
                    break
            lines.append(_truncate_line(draw, word, font, max_width))
            if len(lines) >= max_lines:
                overflow = i < len(words) - 1
                break
            continue

        trial = f"{current} {word}".strip()
        if _text_width(draw, trial, font) <= max_width:
            current = trial
        else:
            if current:
                lines.append(current)
            if len(lines) >= max_lines:
                overflow = True
                current = ""
                break
            current = word

    if current and len(lines) < max_lines:
        lines.append(current)
    elif current:
        overflow = True

    if overflow and lines:
        lines[-1] = _truncate_line(draw, lines[-1], font, max_width, force_ellipsis=True)
    return lines, not overflow


def wrap_multiline(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    max_lines: int = 2,
    bold: bool = True,
    sizes: tuple[int, ...] = (20, 19, 18, 17, 16, 15, 14),
) -> tuple[list[str], ImageFont.FreeTypeFont | ImageFont.ImageFont]:
    """Wählt die größte Schriftgröße, bei der der gesamte Text ohne Abschneiden passt.
    Garantiert immer: keine Zeile überschreitet max_width (notfalls saubere Kürzung mit …)."""
    for size in sizes:
        font = load_font(size, bold=bold)
        lines, complete = _wrap_words_strict(draw, text, font, max_width, max_lines)
        if complete and lines:
            return lines, font

    fallback_font = load_font(sizes[-1], bold=bold)
    lines, _ = _wrap_words_strict(draw, text, fallback_font, max_width, max_lines)
    return lines, fallback_font


def moon_phase_info(now: datetime) -> tuple[float, int, str]:
    """Berechnet aktuelle Mondphase (0..1), Beleuchtung (%) und deutschen Namen."""
    # Referenz-Neumond: 2000-01-06 18:14 UTC
    synodic_month = 29.53058867
    ref_new_moon_ts = 947182440.0
    days_since = (now.timestamp() - ref_new_moon_ts) / 86400.0
    phase = (days_since % synodic_month) / synodic_month
    illum = round(((1.0 - math.cos(2.0 * math.pi * phase)) / 2.0) * 100.0)

    if phase < 0.03 or phase >= 0.97:
        name = "Neumond"
    elif phase < 0.22:
        name = "Zun. Sichel"
    elif phase < 0.28:
        name = "Erstes Viertel"
    elif phase < 0.47:
        name = "Zun. Mond"
    elif phase < 0.53:
        name = "Vollmond"
    elif phase < 0.72:
        name = "Abn. Mond"
    elif phase < 0.78:
        name = "Letztes Viertel"
    else:
        name = "Abn. Sichel"
    return phase, illum, name


def draw_moon_phase_icon(
    draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, phase: float
) -> None:
    """Zeichnet eine astronomisch korrekte Mondscheibe (Nordhalbkugel) in Graustufen."""
    # Schattenseite des Mondes
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=35, outline=0, width=1)
    # Beleuchtete Seite zeilenweise zeichnen
    cos_p = math.cos(2.0 * math.pi * phase)
    r_int = int(math.ceil(r))
    for dy in range(-r_int, r_int + 1):
        val = r * r - dy * dy
        if val <= 0:
            continue
        half_w = math.sqrt(val)
        term_x = half_w * cos_p
        if phase < 0.5:
            # Zunehmend: rechte Seite beleuchtet
            x1 = cx + term_x
            x2 = cx + half_w
        else:
            # Abnehmend: linke Seite beleuchtet
            x1 = cx - half_w
            x2 = cx - term_x
        if x2 > x1 + 0.3:
            draw.line((x1, cy + dy, x2, cy + dy), fill=248, width=1)
    # Sauberer Rand fuer scharfen E-Ink-Kontrast
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=0, width=2)


def draw_moon_badge(
    draw: ImageDraw.ImageDraw, center_x: float, cy: float, now: datetime, font_size: int = 16, radius: float = 10.0
) -> None:
    phase, illum, name = moon_phase_info(now)
    label = f"{name} · {illum}%"
    font = load_font(font_size)
    bbox = draw.textbbox((0, 0), label, font=font)
    text_w = bbox[2] - bbox[0]
    gap = 7.0
    total_w = 2 * radius + gap + text_w
    left_x = center_x - total_w / 2.0
    draw_moon_phase_icon(draw, left_x + radius, cy, radius, phase)
    draw.text((left_x + 2 * radius + gap, cy), label, font=font, fill=50, anchor="lm")


def draw_sun(draw: ImageDraw.ImageDraw, cx: float, cy: float, s: float, lw: int) -> None:
    r = 0.34 * s
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=235, outline=0, width=lw)
    step = 45 if s >= 24 else 60
    for angle in range(0, 360, step):
        rad = math.radians(angle)
        x1 = cx + math.cos(rad) * 0.50 * s
        y1 = cy + math.sin(rad) * 0.50 * s
        x2 = cx + math.cos(rad) * 0.76 * s
        y2 = cy + math.sin(rad) * 0.76 * s
        draw.line((x1, y1, x2, y2), fill=0, width=lw)


def draw_moon(draw: ImageDraw.ImageDraw, cx: float, cy: float, s: float, lw: int) -> None:
    r = 0.52 * s
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=40, outline=0, width=max(1, lw - 1))
    cut_r = 0.44 * s
    cut_cx = cx + 0.30 * s
    cut_cy = cy - 0.14 * s
    draw.ellipse(
        (cut_cx - cut_r, cut_cy - cut_r, cut_cx + cut_r, cut_cy + cut_r),
        fill=255,
        outline=255,
    )


def draw_cloud(
    draw: ImageDraw.ImageDraw, cx: float, cy: float, s: float, fill: int = 230, lw: int = 3
) -> None:
    circles = [
        (cx - 0.42 * s, cy + 0.10 * s, 0.34 * s),
        (cx - 0.08 * s, cy - 0.14 * s, 0.44 * s),
        (cx + 0.34 * s, cy + 0.08 * s, 0.36 * s),
    ]
    base_y1 = cy + 0.10 * s
    base_y2 = cy + 0.44 * s
    for x, y, r in circles:
        draw.ellipse((x - r - lw, y - r - lw, x + r + lw, y + r + lw), fill=0)
    draw.rectangle((cx - 0.42 * s, base_y1, cx + 0.34 * s, base_y2 + lw), fill=0)
    for x, y, r in circles:
        draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)
    draw.rectangle((cx - 0.42 * s, base_y1, cx + 0.34 * s, base_y2), fill=fill)


def draw_weather_icon(
    draw: ImageDraw.ImageDraw,
    cond: str,
    cx: float,
    cy: float,
    size: int,
    is_day: bool = True,
) -> None:
    s = size * 0.48
    lw = max(2, int(size * 0.032))

    if cond == "clear":
        if is_day:
            draw_sun(draw, cx, cy, s, lw)
        else:
            draw_moon(draw, cx, cy, s, lw)
    elif cond == "partly":
        if is_day:
            draw_sun(draw, cx + s * 0.28, cy - s * 0.28, s * 0.62, max(2, lw - 1))
        else:
            draw_moon(draw, cx + s * 0.34, cy - s * 0.34, s * 0.64, max(2, lw - 1))
        draw_cloud(draw, cx - s * 0.08, cy + s * 0.16, s * 0.85, fill=235, lw=lw)
    elif cond == "cloudy":
        draw_cloud(draw, cx, cy + s * 0.08, s * 0.95, fill=215, lw=lw)
    elif cond == "fog":
        draw_cloud(draw, cx, cy - s * 0.18, s * 0.84, fill=225, lw=lw)
        for dy, span in [(0.34, 0.56), (0.52, 0.44)]:
            y = cy + dy * s
            draw.line((cx - span * s, y, cx + span * s, y), fill=60, width=lw)
    elif cond in ("rain", "heavy_rain"):
        draw_cloud(draw, cx, cy - s * 0.18, s * 0.86, fill=205 if cond == "heavy_rain" else 220, lw=lw)
        drops = (-0.42, -0.14, 0.14, 0.42) if cond == "heavy_rain" else (-0.34, 0.0, 0.34)
        for dx in drops:
            rx = cx + dx * s
            draw.line((rx, cy + 0.32 * s, rx - 0.12 * s, cy + 0.64 * s), fill=0, width=lw)
    elif cond == "snow":
        draw_cloud(draw, cx, cy - s * 0.18, s * 0.86, fill=235, lw=lw)
        r = max(2, s * 0.09)
        for dx, dy in [(-0.34, 0.44), (0.0, 0.58), (0.34, 0.44)]:
            sx, sy = cx + dx * s, cy + dy * s
            draw.ellipse((sx - r, sy - r, sx + r, sy + r), fill=0)
    elif cond == "storm":
        draw_cloud(draw, cx, cy - s * 0.22, s * 0.86, fill=190, lw=lw)
        bolt = [
            (cx + 0.06 * s, cy + 0.22 * s),
            (cx - 0.16 * s, cy + 0.48 * s),
            (cx + 0.02 * s, cy + 0.48 * s),
            (cx - 0.12 * s, cy + 0.74 * s),
            (cx + 0.20 * s, cy + 0.40 * s),
            (cx + 0.02 * s, cy + 0.40 * s),
        ]
        draw.polygon(bolt, fill=0)
    else:
        draw_cloud(draw, cx, cy + s * 0.08, s * 0.90, fill=220, lw=lw)


def parse_hourly(data: dict, tz: ZoneInfo) -> list[dict]:
    hourly = data.get("hourly", {})
    times = hourly.get("time", [])
    temps = hourly.get("temperature_2m", [])
    probs = hourly.get("precipitation_probability", [])
    precips = hourly.get("precipitation", [])
    codes = hourly.get("weather_code", [])
    winds = hourly.get("wind_speed_10m", [])
    dirs = hourly.get("wind_direction_10m", [])
    is_days = hourly.get("is_day", [])

    def at(arr: list, idx: int, default=None):
        if idx < len(arr) and arr[idx] is not None:
            return arr[idx]
        return default

    entries = []
    for i, iso_time in enumerate(times):
        dt = parse_local_dt(iso_time, tz)
        wind_kmh = num(at(winds, i, 0.0))
        wind_deg = at(dirs, i, None)
        cond_key, cond_text = decode_wmo(at(codes, i, None))
        entries.append(
            {
                "dt": dt,
                "temp_c": num(at(temps, i, 0.0)),
                "precip_prob": at(probs, i, None),
                "precip_mm": max(0.0, num(at(precips, i, 0.0))),
                "cond_key": cond_key,
                "cond_text": cond_text,
                "wind_kmh": wind_kmh,
                "wind_dir": compass_from_deg(wind_deg, wind_kmh),
                "is_day": bool(at(is_days, i, 1)),
            }
        )
    return entries


def parse_daily(data: dict) -> list[dict]:
    daily = data.get("daily", {})
    dates = daily.get("time", [])
    codes = daily.get("weather_code", [])
    tmaxs = daily.get("temperature_2m_max", [])
    tmins = daily.get("temperature_2m_min", [])
    sunrises = daily.get("sunrise", [])
    sunsets = daily.get("sunset", [])
    psums = daily.get("precipitation_sum", [])
    pprobs = daily.get("precipitation_probability_max", [])

    def at(arr: list, idx: int, default=None):
        if idx < len(arr) and arr[idx] is not None:
            return arr[idx]
        return default

    days = []
    for i, date_str in enumerate(dates):
        cond_key, cond_text = decode_wmo(at(codes, i, None))
        days.append(
            {
                "date": datetime.fromisoformat(date_str).date(),
                "cond_key": cond_key,
                "cond_text": cond_text,
                "t_max": num(at(tmaxs, i, 0.0)),
                "t_min": num(at(tmins, i, 0.0)),
                "sunrise": fmt_hhmm(at(sunrises, i, None)),
                "sunset": fmt_hhmm(at(sunsets, i, None)),
                "precip_mm": max(0.0, num(at(psums, i, 0.0))),
                "precip_prob": at(pprobs, i, None),
            }
        )
    return days


def draw_outfit_card(
    draw: ImageDraw.ImageDraw,
    card_top: int,
    card_bottom: int,
    outfit_text: str,
    umbrella: str,
    compact: bool = False,
) -> None:
    """Zeichnet die gut lesbare Kleidungs- & Regenschirm-Empfehlungskarte ohne Überschrift."""
    draw.rounded_rectangle((32, card_top, 568, card_bottom), radius=10, fill=244, outline=0, width=2)

    pad_y = 12 if compact else 16
    body_top = card_top + pad_y
    body_h = (card_bottom - card_top) - 2 * pad_y
    sizes = (20, 19, 18, 17, 16) if compact else (23, 22, 21, 20, 19, 18)
    max_lines = 5
    lines, font = wrap_multiline(
        draw, outfit_text, max_width=504, max_lines=max_lines, bold=False, sizes=sizes
    )
    fsize = int(getattr(font, "size", 19))
    line_h = fsize + (6 if compact else 8)
    total_h = len(lines) * line_h
    y_cur = body_top + max(0, (body_h - total_h) // 2)
    for line in lines:
        draw.text((48, y_cur), line, font=font, fill=10, anchor="lt")
        y_cur += line_h


def render_image(data: dict, demo: bool = False, force_morning: bool = False) -> Image.Image:
    tz = ZoneInfo(TIMEZONE)
    now = datetime.now(tz)

    cur = data.get("current", {})
    cur_temp = num(cur.get("temperature_2m"))
    cur_feels = num(cur.get("apparent_temperature"), cur_temp)
    cur_rh = num(cur.get("relative_humidity_2m"))
    cur_pressure = num(cur.get("pressure_msl"))
    cur_wind = num(cur.get("wind_speed_10m"))
    cur_gust = num(cur.get("wind_gusts_10m"), cur_wind)
    cur_dir = compass_from_deg(cur.get("wind_direction_10m"), cur_wind)
    cur_is_day = bool(cur.get("is_day", 1))
    cur_cond_key, cur_cond_text = decode_wmo(cur.get("weather_code"))

    hourly_entries = parse_hourly(data, tz)
    daily_entries = parse_daily(data)

    today_date = now.date()
    today_daily = next((d for d in daily_entries if d["date"] == today_date), daily_entries[0] if daily_entries else None)
    tomorrow_day = next((d for d in daily_entries if d["date"] > today_date), None)

    t_min_today = today_daily["t_min"] if today_daily else cur_temp
    t_max_today = today_daily["t_max"] if today_daily else cur_temp
    cond_key_today = today_daily["cond_key"] if today_daily else cur_cond_key
    cond_text_today = today_daily["cond_text"] if today_daily else cur_cond_text
    daily_prob_today = today_daily["precip_prob"] if today_daily else None
    daily_mm_today = today_daily["precip_mm"] if today_daily else 0.0

    umbrella = determine_umbrella_status(
        hourly_entries, today_date, cond_key_today, daily_prob_today, daily_mm_today
    )

    morning_text, morning_outfit, good_news_text, good_news_url = resolve_morning_content(
        now=now,
        hourly_entries=hourly_entries,
        cond_key=cond_key_today,
        cond_text=cond_text_today,
        t_min=t_min_today,
        t_max=t_max_today,
        cur_feels=cur_feels,
        cur_wind=cur_wind,
        cur_gust=cur_gust,
        umbrella=umbrella,
        precip_prob=daily_prob_today,
        precip_mm=daily_mm_today,
        demo=demo,
        force=force_morning,
    )

    if morning_outfit:
        outfit_text = morning_outfit
    else:
        outfit_text = resolve_outfit_advice(
            now=now,
            hourly_entries=hourly_entries,
            cond_key=cond_key_today,
            cond_text=cond_text_today,
            t_min=t_min_today,
            t_max=t_max_today,
            cur_feels=cur_feels,
            cur_wind=cur_wind,
            cur_gust=cur_gust,
            umbrella=umbrella,
            demo=demo,
        )

    img = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(img)

    date_left = f"{WEEKDAYS[now.weekday()]}, {now.strftime('%d.%m.')}"
    time_right = f"Stand {now.strftime('%H:%M')}"

    if today_daily:
        t_min_0 = round(today_daily["t_min"])
        t_max_0 = round(today_daily["t_max"])
        p_mm_0 = today_daily["precip_mm"]
        p_prob_0 = today_daily["precip_prob"]
        if p_prob_0 is not None and p_mm_0 >= 0.1:
            rain_label = f"Regen: {round(float(p_prob_0))}% ({fmt_mm(p_mm_0)})"
        elif p_prob_0 is not None:
            rain_label = f"Regen: {round(float(p_prob_0))} %"
        else:
            rain_label = f"Regen: {fmt_mm(p_mm_0)}"
        sun_label = f"{today_daily['sunrise']}–{today_daily['sunset']}"
    else:
        t_min_0 = t_max_0 = round(cur_temp)
        rain_label = "Regen: 0 mm"
        sun_label = "--:--"

    if morning_text:
        # --- MORGEN-LAYOUT (05:00 - 08:00): Morgen-Karte + Aktuell + Kleidung & Schirm + Stunden + Morgen ---
        draw.text((32, 26), date_left, font=load_font(26, bold=True), fill=0, anchor="lm")
        draw.text((568, 26), time_right, font=load_font(20), fill=50, anchor="rm")
        draw.line((32, 46, 568, 46), fill=0, width=2)

        qr_img = build_qr_image(good_news_url, max_px=88) if good_news_text else None
        card_top = 56
        text_left = 44
        if qr_img is not None:
            qr_w, qr_h = qr_img.size
            qr_x = 568 - 8 - qr_w
            text_max_w = qr_x - text_left - 12
        else:
            qr_w = qr_h = qr_x = 0
            text_max_w = 512

        g_lines, g_font = wrap_multiline(
            draw, morning_text, max_width=text_max_w, max_lines=2, bold=True, sizes=(18, 17, 16, 15)
        )
        g_line_h = int(getattr(g_font, "size", 17)) + 4

        n_lines: list[str] = []
        n_font = load_font(14, bold=False)
        n_line_h = 17
        if good_news_text:
            news_full = f"Gute Nachricht: {good_news_text}"
            n_lines, n_font = wrap_multiline(
                draw, news_full, max_width=text_max_w, max_lines=2, bold=False, sizes=(15, 14, 13)
            )
            n_line_h = int(getattr(n_font, "size", 14)) + 3

        content_h = len(g_lines) * g_line_h + (10 + len(n_lines) * n_line_h if good_news_text else 0)
        card_h = max(content_h + 16, (qr_h + 14) if qr_img is not None else 0)
        card_bottom = min(162, card_top + card_h)
        actual_card_h = card_bottom - card_top

        draw.rounded_rectangle((32, card_top, 568, card_bottom), radius=8, fill=242, outline=0, width=2)
        y_cur = card_top + max(6, (actual_card_h - content_h) // 2)
        for line in g_lines:
            draw.text((text_left, y_cur), line, font=g_font, fill=0, anchor="lt")
            y_cur += g_line_h
        if good_news_text:
            sep_y = y_cur + 3
            sep_right = (qr_x - 12) if qr_img is not None else 554
            draw.line((text_left, sep_y, sep_right, sep_y), fill=175, width=1)
            y_cur = sep_y + 6
            for line in n_lines:
                draw.text((text_left, y_cur), line, font=n_font, fill=30, anchor="lt")
                y_cur += n_line_h
        if qr_img is not None:
            qr_y = card_top + (actual_card_h - qr_h) // 2
            img.paste(qr_img, (qr_x, qr_y))
            draw.rectangle((qr_x - 1, qr_y - 1, qr_x + qr_w, qr_y + qr_h), outline=160, width=1)

        # Kompaktes Aktuelles Wetter
        cur_top = card_bottom + 8
        draw_weather_icon(draw, cur_cond_key, 118, cur_top + 44, 94, is_day=cur_is_day)
        draw_moon_badge(draw, 118, cur_top + 106, now, font_size=15, radius=8.5)
        draw.text((216, cur_top - 4), f"{round(cur_temp)}°", font=load_font(74, bold=True), fill=0, anchor="lt")
        draw.text((220, cur_top + 70), cur_cond_text, font=load_font(22, bold=True), fill=0, anchor="lt")
        gust_part = f" (Böen {round(cur_gust)})" if cur_gust > cur_wind + 2 else ""
        detail_str = f"Gefühlt {round(cur_feels)}° · Wind {round(cur_wind)} km/h {cur_dir}{gust_part}"
        detail_font = load_font(16)
        if _text_width(draw, detail_str, detail_font) > 348:
            detail_str = f"Gefühlt {round(cur_feels)}° · Wind {round(cur_wind)} {cur_dir}{gust_part}"
        draw.text((220, cur_top + 98), detail_str, font=detail_font, fill=50, anchor="lt")

        # Tages-Infoleiste
        bar_top = cur_top + 124
        bar_bottom = bar_top + 40
        bar_mid = (bar_top + bar_bottom) / 2
        draw.rounded_rectangle((32, bar_top, 568, bar_bottom), radius=8, fill=238, outline=120, width=2)
        draw.text((46, bar_mid), f"Tag: {t_min_0}° / {t_max_0}°", font=load_font(18, bold=True), fill=0, anchor="lm")
        draw.text((314, bar_mid), rain_label, font=load_font(17), fill=0, anchor="mm")
        draw.text((554, bar_mid), sun_label, font=load_font(18), fill=0, anchor="rm")

        # Große Kleidungs- & Schirm-Karte
        outfit_top = bar_bottom + 10
        outfit_bottom = outfit_top + 150
        draw_outfit_card(draw, outfit_top, outfit_bottom, outfit_text, umbrella, compact=True)

        # Nächste Stunden (5 breite Spalten)
        hourly_top = outfit_bottom + 12
        future_hourly = [e for e in hourly_entries if e["dt"] > now]
        upcoming = future_hourly[::HOURLY_STEP][:5]
        horizon_h = max(1, round((upcoming[-1]["dt"] - now).total_seconds() / 3600)) if upcoming else 10
        draw.text((32, hourly_top), f"Nächste {horizon_h} Stunden", font=load_font(20, bold=True), fill=35, anchor="lt")
        col_w = 536 / 5
        for slot, s in enumerate(upcoming):
            cx = 32 + col_w / 2 + slot * col_w
            draw.text((cx, hourly_top + 40), s["dt"].strftime("%H:%M"), font=load_font(19, bold=True), fill=0, anchor="mm")
            draw_weather_icon(draw, s["cond_key"], cx, hourly_top + 78, 42, is_day=s["is_day"])
            draw.text((cx, hourly_top + 114), f"{round(s['temp_c'])}°", font=load_font(22, bold=True), fill=0, anchor="mm")
            draw.text((cx, hourly_top + 137), f"{round(s['wind_kmh'])} {s['wind_dir']}", font=load_font(15), fill=55, anchor="mm")
            p_str = fmt_mm(s["precip_mm"]) if s["precip_mm"] >= 0.1 else (f"{round(float(s['precip_prob']))} %" if s["precip_prob"] is not None else "0 mm")
            draw.text((cx, hourly_top + 155), p_str, font=load_font(15), fill=75, anchor="mm")

        div_y = min(694, hourly_top + 170)
        draw.line((32, div_y, 568, div_y), fill=140, width=1)

        if tomorrow_day:
            title_y = div_y + 10
            draw.text((32, title_y), "Morgen", font=load_font(20, bold=True), fill=35, anchor="lt")
            yc = min(766, title_y + 46)
            d_min, d_max = round(tomorrow_day["t_min"]), round(tomorrow_day["t_max"])
            d_prob, d_mm = tomorrow_day["precip_prob"], tomorrow_day["precip_mm"]
            d_rain = (
                f"Regen: {round(float(d_prob))}% · {fmt_mm(d_mm)}"
                if d_prob is not None and d_mm >= 0.1
                else (f"Regen: {round(float(d_prob))} %" if d_prob is not None else f"Regen: {fmt_mm(d_mm)}")
            )
            draw.text((32, yc), WEEKDAYS[tomorrow_day["date"].weekday()], font=load_font(24, bold=True), fill=0, anchor="lm")
            draw_weather_icon(draw, tomorrow_day["cond_key"], 210, yc, 42, is_day=True)
            draw.text((244, yc - 11), tomorrow_day["cond_text"], font=load_font(19), fill=20, anchor="lm")
            draw.text((244, yc + 13), d_rain, font=load_font(15), fill=65, anchor="lm")
            draw.text((568, yc), f"{d_min}° / {d_max}°", font=load_font(24, bold=True), fill=0, anchor="rm")
    else:
        # --- TAGES-LAYOUT (08:00 - 24:00): Aktuell + Große Kleidung & Schirm-Karte + Stunden + Morgen ---
        draw.text((32, 28), date_left, font=load_font(28, bold=True), fill=0, anchor="lm")
        draw.text((568, 28), time_right, font=load_font(22), fill=50, anchor="rm")
        draw.line((32, 50, 568, 50), fill=0, width=2)

        # Aktuelles Wetter (groß & auf einen Blick)
        cur_top = 60
        draw_weather_icon(draw, cur_cond_key, 124, cur_top + 54, 118, is_day=cur_is_day)
        draw_moon_badge(draw, 124, cur_top + 130, now, font_size=17, radius=9.5)
        draw.text((232, cur_top - 4), f"{round(cur_temp)}°", font=load_font(90, bold=True), fill=0, anchor="lt")
        draw.text((236, cur_top + 88), cur_cond_text, font=load_font(25, bold=True), fill=0, anchor="lt")
        gust_part = f" (Böen {round(cur_gust)})" if cur_gust > cur_wind + 2 else ""
        detail_str = f"Gefühlt {round(cur_feels)}° · Wind {round(cur_wind)} km/h {cur_dir}{gust_part}"
        detail_font = load_font(18)
        if _text_width(draw, detail_str, detail_font) > 332:
            detail_font = load_font(16)
        draw.text((236, cur_top + 120), detail_str, font=detail_font, fill=50, anchor="lt")

        # Tages-Infoleiste
        bar_top = 216
        bar_bottom = bar_top + 48
        bar_mid = (bar_top + bar_bottom) / 2
        draw.rounded_rectangle((32, bar_top, 568, bar_bottom), radius=8, fill=238, outline=120, width=2)
        draw.text((48, bar_mid), f"Tag: {t_min_0}° / {t_max_0}°", font=load_font(19, bold=True), fill=0, anchor="lm")
        draw.text((314, bar_mid), rain_label, font=load_font(18), fill=0, anchor="mm")
        draw.text((552, bar_mid), sun_label, font=load_font(19), fill=0, anchor="rm")

        # HERO: Große Kleidungs- & Regenschirm-Karte (192px hoch, 20-21pt Fließtext!)
        outfit_top = 276
        outfit_bottom = 468
        draw_outfit_card(draw, outfit_top, outfit_bottom, outfit_text, umbrella, compact=False)

        # Nächste Stunden (5 breite Spalten)
        hourly_top = 482
        future_hourly = [e for e in hourly_entries if e["dt"] > now]
        upcoming = future_hourly[::HOURLY_STEP][:5]
        horizon_h = max(1, round((upcoming[-1]["dt"] - now).total_seconds() / 3600)) if upcoming else 10
        draw.text((32, hourly_top), f"Nächste {horizon_h} Stunden", font=load_font(22, bold=True), fill=35, anchor="lt")
        col_w = 536 / 5
        for slot, s in enumerate(upcoming):
            cx = 32 + col_w / 2 + slot * col_w
            draw.text((cx, hourly_top + 44), s["dt"].strftime("%H:%M"), font=load_font(21, bold=True), fill=0, anchor="mm")
            draw_weather_icon(draw, s["cond_key"], cx, hourly_top + 88, 48, is_day=s["is_day"])
            draw.text((cx, hourly_top + 130), f"{round(s['temp_c'])}°", font=load_font(24, bold=True), fill=0, anchor="mm")
            draw.text((cx, hourly_top + 156), f"{round(s['wind_kmh'])} {s['wind_dir']}", font=load_font(16), fill=55, anchor="mm")
            p_str = fmt_mm(s["precip_mm"]) if s["precip_mm"] >= 0.1 else (f"{round(float(s['precip_prob']))} %" if s["precip_prob"] is not None else "0 mm")
            draw.text((cx, hourly_top + 176), p_str, font=load_font(16), fill=75, anchor="mm")

        div_y = 678
        draw.line((32, div_y, 568, div_y), fill=140, width=1)

        # Morgen (1 große, gut lesbare Zeile)
        if tomorrow_day:
            title_y = div_y + 12
            draw.text((32, title_y), "Morgen", font=load_font(22, bold=True), fill=35, anchor="lt")
            yc = 752
            d_min, d_max = round(tomorrow_day["t_min"]), round(tomorrow_day["t_max"])
            d_prob, d_mm = tomorrow_day["precip_prob"], tomorrow_day["precip_mm"]
            d_rain = (
                f"Regen: {round(float(d_prob))}% · {fmt_mm(d_mm)}"
                if d_prob is not None and d_mm >= 0.1
                else (f"Regen: {round(float(d_prob))} %" if d_prob is not None else f"Regen: {fmt_mm(d_mm)}")
            )
            draw.text((32, yc), WEEKDAYS[tomorrow_day["date"].weekday()], font=load_font(26, bold=True), fill=0, anchor="lm")
            draw_weather_icon(draw, tomorrow_day["cond_key"], 212, yc, 46, is_day=True)
            draw.text((248, yc - 12), tomorrow_day["cond_text"], font=load_font(21), fill=20, anchor="lm")
            draw.text((248, yc + 14), d_rain, font=load_font(17), fill=65, anchor="lm")
            draw.text((568, yc), f"{d_min}° / {d_max}°", font=load_font(26, bold=True), fill=0, anchor="rm")

    return img


def main() -> None:
    parser = argparse.ArgumentParser(description="Erzeugt das 600x800-Wetterbild für den Kindle Keyboard.")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Erzeugt ein Vorschaubild mit Beispieldaten (ohne Internetverbindung).",
    )
    parser.add_argument(
        "--morning",
        action="store_true",
        help="Zeigt die Morgennachricht unabhängig von der Uhrzeit (zum Testen).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help="Zielpfad für das PNG-Bild (Standard: output/wetter.png).",
    )
    args = parser.parse_args()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    data = build_demo_data(ZoneInfo(TIMEZONE)) if args.demo else fetch_weather()
    img = render_image(data, demo=args.demo, force_morning=args.morning)
    img.save(args.output, format="PNG")
    mode = "DEMO" if args.demo else (WEATHER_MODEL or "best_match")
    print(f"Gespeichert: {args.output} (Open-Meteo / {mode})")


if __name__ == "__main__":
    main()
