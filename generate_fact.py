from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw

from generate_weather import (
    GEMINI_MODEL,
    HEIGHT,
    TIMEZONE,
    WEEKDAYS,
    WIDTH,
    _clean_text,
    _resolve_clean_url,
    _text_width,
    build_qr_image,
    load_font,
    wrap_multiline,
)

OUTPUT_PATH = Path("output/fact.png")
DATE_STAMP_PATH = Path("output/fact_date.txt")
REMOTE_FACT_DATE_URL = os.getenv(
    "REMOTE_FACT_DATE_URL", "http://wetter.thomas-prenner.at/fact_date.txt"
).strip()

MONTH_NAMES = [
    "Jänner",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]

# Wikipedia/Geschichtewiki verwenden im URL-Pfad oft "Januar" statt "Jänner"
MONTH_URL_NAMES = [
    "Jänner",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]

FALLBACK_FACTS: list[dict[str, str]] = [
    {
        "year": "1857",
        "headline": "Kaiser Franz Joseph befiehlt die Ringstraße",
        "body": (
            "Mit dem berühmten Handschreiben 'Es ist Mein Wille' gab Kaiser Franz Joseph "
            "den Startschuss für den Abriss der alten Wiener Stadtmauern. An ihrer Stelle "
            "entstand die prachtvolle Ringstraße mit Oper, Parlament, Rathaus und Universität "
            "– das architektonische Gesicht des modernen Wien."
        ),
        "detail": "Schauplatz: Wiener Ringstraße (1. Bezirk)",
        "source_label": "Wien Geschichte Wiki",
        "url": "https://www.geschichtewiki.wien.gv.at/Ringstraße",
    },
    {
        "year": "1897",
        "headline": "Das Wiener Riesenrad dreht seine ersten Runden",
        "body": (
            "Zum 50. Thronjubiläum von Kaiser Franz Joseph wurde im Wiener Prater das "
            "64,75 Meter hohe Riesenrad errichtet. Von den einst 30 Waggons blieben nach "
            "dem Wiederaufbau 1947 fünfzehn erhalten – bis heute dreht sich das Wahrzeichen "
            "gemütlich mit knapp 2,7 km/h."
        ),
        "detail": "Schauplatz: Wurstelprater (2. Bezirk)",
        "source_label": "Wien Geschichte Wiki",
        "url": "https://www.geschichtewiki.wien.gv.at/Riesenrad",
    },
    {
        "year": "1873",
        "headline": "Frisches Hochquellwasser direkt aus den Alpen",
        "body": (
            "Mit der Eröffnung der Ersten Wiener Hochquellenleitung floss erstmals "
            "glasklares Quellwasser aus dem Schneeberg- und Raxgebiet direkt in die "
            "Stadt. Das Wasser legt rund 95 Kilometer ganz ohne Pumpen nur durch das "
            "natürliche Gefälle bis nach Wien zurück."
        ),
        "detail": "Schauplatz: Hochstrahlbrunnen am Schwarzenbergplatz",
        "source_label": "Wien Geschichte Wiki",
        "url": "https://www.geschichtewiki.wien.gv.at/Erste_Hochquellenleitung",
    },
]


def _default_date_url(now: datetime) -> str:
    month_name = MONTH_URL_NAMES[now.month - 1]
    return f"https://www.geschichtewiki.wien.gv.at/{now.day}._{month_name}"


def remote_fact_is_today(today_iso: str) -> bool:
    """Prüft, ob auf dem Webspace bereits der Fact für das heutige Datum liegt."""
    if not REMOTE_FACT_DATE_URL:
        return False
    try:
        resp = requests.get(
            REMOTE_FACT_DATE_URL,
            params={"t": str(int(datetime.now().timestamp()))},
            headers={"User-Agent": "Mozilla/5.0 KindleWetter/1.0"},
            timeout=6,
        )
        if resp.ok and resp.text.strip() == today_iso:
            return True
    except Exception:
        pass
    return False


def _extract_json(raw: str) -> dict | None:
    text = raw.strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except Exception:
        return None


def _pick_best_url(chunks: list[dict], fallback_url: str) -> tuple[str, str]:
    """Wählt die sauberste Quellen-URL aus Gemini Grounding-Chunks."""
    resolved_candidates: list[tuple[int, str, str]] = []
    for chunk in chunks:
        web = chunk.get("web", {}) or {}
        uri = str(web.get("uri") or "").strip()
        title = str(web.get("title") or "").strip()
        if not uri.startswith(("http://", "https://")):
            continue
        url = _resolve_clean_url(uri)
        if "vertexaisearch.cloud.google.com" in url or len(url) > 190:
            continue
        host = urlparse(url).netloc.lower()
        priority = 3
        if "geschichtewiki.wien.gv.at" in host:
            priority = 0
        elif "wikipedia.org" in host:
            priority = 1
        elif "wien.gv.at" in host or "orf.at" in host:
            priority = 2
        resolved_candidates.append((priority, url, title))

    if resolved_candidates:
        resolved_candidates.sort(key=lambda item: item[0])
        _, best_url, best_title = resolved_candidates[0]
        return best_url, best_title

    return fallback_url, "Wien Geschichte Wiki"


def _nice_source_label(url: str, hint: str = "") -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if "geschichtewiki.wien.gv.at" in host:
        return "Wien Geschichte Wiki"
    if "de.wikipedia.org" in host or "wikipedia.org" in host:
        return "Wikipedia"
    if "wien.orf.at" in host or "orf.at" in host:
        return "ORF Wien"
    if "wien.gv.at" in host:
        return "Stadt Wien"
    if hint:
        return _clean_text(hint, max_len=34)
    return host or "Wien-Archiv"


def fetch_vienna_fact_via_gemini(now: datetime) -> dict[str, str] | None:
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        return None

    day = now.day
    month_de = MONTH_NAMES[now.month - 1]
    fallback_url = _default_date_url(now)

    prompt = (
        f"Nutze unbedingt die Google-Suche (z. B. auf geschichtewiki.wien.gv.at oder de.wikipedia.org) "
        f"und finde EINEN echten, historisch belegten, unterhaltsamen oder kuriosen Wien-Fakt bzw. "
        f"ein besonderes Ereignis in Wien, das genau am Kalendertag {day}. {month_de} stattgefunden hat "
        f"(z. B. Eröffnung eines bekannten Bauwerks/Lokals, Uraufführung, Kuriosität, Erfindung, Stadtgeschichte). "
        f"Wähle etwas Spannendes und Freundliches (keine Kriege, Katastrophen oder düsteren Themen).\n\n"
        f"Antworte AUSSCHLIESSLICH als kompaktes JSON-Objekt mit genau diesen Feldern:\n"
        f'{{"year": "1897", "headline": "...", "body": "...", "detail": "...", "source_label": "..."}}\n'
        f"Regeln:\n"
        f"- year: die vierstellige Jahreszahl des Ereignisses (oder leerer String, falls zeitlose Tradition).\n"
        f"- headline: knackige deutsche Überschrift (30 bis 55 Zeichen, OHNE Jahreszahl am Anfang).\n"
        f"- body: fesselnd und leicht verständlich auf Deutsch erzählt (280 bis 410 Zeichen, 3 bis 4 runde Sätze).\n"
        f"- detail: 1 kurzer Zusatz-Hinweis oder Schauplatz in Wien (max. 72 Zeichen, z. B. 'Schauplatz: ...' oder 'Wusstest du? ...').\n"
        f"- source_label: kurzer Name der Quelle (z. B. 'Wien Geschichte Wiki' oder 'Wikipedia').\n"
        f"- Echte deutsche Umlaute (ä, ö, ü, ß – niemals ae/oe/ue), KEINE Emojis, KEIN Markdown."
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
                    "generationConfig": {"temperature": 0.6, "maxOutputTokens": 550},
                },
                timeout=30,
            )
            if not resp.ok:
                print(f"Gemini Wien-Fact Hinweis ({resp.status_code}): nutze Fallback", file=sys.stderr)
                return None

            data = resp.json()
            cand = data["candidates"][0]
            parts = cand.get("content", {}).get("parts", [])
            raw_text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            obj = _extract_json(raw_text)
            if not obj:
                continue

            headline = _clean_text(str(obj.get("headline") or ""), max_len=68)
            body = _clean_text(str(obj.get("body") or ""), max_len=460)
            detail = _clean_text(str(obj.get("detail") or ""), max_len=85)
            year_raw = re.sub(r"[^0-9]", "", str(obj.get("year") or ""))[:4]
            source_hint = _clean_text(str(obj.get("source_label") or ""), max_len=36)

            if len(headline) < 8 or len(body) < 60:
                continue

            chunks = cand.get("groundingMetadata", {}).get("groundingChunks", [])
            best_url, chunk_title = _pick_best_url(chunks, fallback_url)
            source_label = _nice_source_label(best_url, source_hint or chunk_title)

            return {
                "year": year_raw,
                "headline": headline,
                "body": body,
                "detail": detail,
                "source_label": source_label,
                "url": best_url,
            }
        except Exception as exc:
            print(f"Gemini Wien-Fact Fehler ({exc}): nutze Fallback", file=sys.stderr)
            return None
    return None


def resolve_vienna_fact(now: datetime, demo: bool = False) -> dict[str, str]:
    if not demo:
        live = fetch_vienna_fact_via_gemini(now)
        if live:
            return live

    if now.month == 12 and now.day == 24:
        return {
            "year": "1837",
            "headline": "Kaiserin Sisi wird am Heiligabend geboren",
            "body": (
                "Am 24. Dezember 1837 kam Elisabeth in Bayern – später als Kaiserin Sisi "
                "weltberühmt – zur Welt. Mit 16 Jahren zog sie nach Wien in die Hofburg, "
                "wo sie das strenge Hofzeremoniell rasch aufmischte, lange Ausritte liebte "
                "und bis heute das Wiener Stadtbild prägt."
            ),
            "detail": "Schauplatz: Hofburg & Sisi Museum (1. Bezirk)",
            "source_label": "Wien Geschichte Wiki",
            "url": "https://www.geschichtewiki.wien.gv.at/Elisabeth_(Kaiserin)",
        }

    idx = now.timetuple().tm_yday % len(FALLBACK_FACTS)
    return dict(FALLBACK_FACTS[idx])


def draw_riesenrad_emblem(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float = 24.0) -> None:
    """Minimalistisches Wiener-Riesenrad-Vektor-Emblem für scharfen E-Ink-Kontrast."""
    # Äußerer & innerer Ring
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=0, width=2)
    r_in = r * 0.72
    draw.ellipse((cx - r_in, cy - r_in, cx + r_in, cy + r_in), outline=80, width=1)
    # Speichen & kleine Waggons
    for deg in range(0, 360, 45):
        rad = math.radians(deg)
        x_out = cx + math.cos(rad) * r
        y_out = cy + math.sin(rad) * r
        draw.line((cx, cy, x_out, y_out), fill=110, width=1)
        wx = cx + math.cos(rad) * (r * 0.96)
        wy = cy + math.sin(rad) * (r * 0.96)
        draw.rectangle((wx - 2.5, wy - 2.0, wx + 2.5, wy + 2.0), fill=0)
    # Stützpfeiler (A-Form)
    draw.line((cx, cy, cx - r * 0.58, cy + r * 1.12), fill=0, width=2)
    draw.line((cx, cy, cx + r * 0.58, cy + r * 1.12), fill=0, width=2)
    draw.line((cx - r * 0.72, cy + r * 1.12, cx + r * 0.72, cy + r * 1.12), fill=0, width=2)
    draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=0)


def render_fact_image(fact: dict[str, str], now: datetime) -> Image.Image:
    img = Image.new("L", (WIDTH, HEIGHT), 255)
    draw = ImageDraw.Draw(img)

    # --- Header ---
    date_left = f"{WEEKDAYS[now.weekday()]}, {now.strftime('%d.%m.')}"
    draw.text((32, 28), date_left, font=load_font(28, bold=True), fill=0, anchor="lm")
    draw.text((568, 28), "HEUTE IN WIEN", font=load_font(19, bold=True), fill=55, anchor="rm")
    draw.line((32, 52, 568, 52), fill=0, width=2)

    # --- Datums-/Jahres-Badge + Riesenrad-Emblem ---
    month_upper = MONTH_NAMES[now.month - 1].upper()
    year = fact.get("year", "").strip()
    badge_text = f"{now.day}. {month_upper} {year}" if year else f"{now.day}. {month_upper}"
    badge_font = load_font(21, bold=True)
    badge_w = _text_width(draw, badge_text, badge_font) + 34
    badge_top = 72
    badge_bottom = 114
    draw.rounded_rectangle(
        (32, badge_top, min(490, 32 + badge_w), badge_bottom),
        radius=8,
        fill=0,
    )
    draw.text(
        (32 + min(458, badge_w) / 2, (badge_top + badge_bottom) / 2),
        badge_text,
        font=badge_font,
        fill=255,
        anchor="mm",
    )
    draw_riesenrad_emblem(draw, cx=540, cy=94, r=22)

    # --- Große Überschrift ---
    headline = fact.get("headline", "Wien-Geschichte zum heutigen Tag")
    h_lines, h_font = wrap_multiline(
        draw,
        headline,
        max_width=536,
        max_lines=3,
        bold=True,
        sizes=(31, 29, 27, 25, 23),
    )
    h_size = int(getattr(h_font, "size", 28))
    h_line_h = h_size + 7
    y_head = 132
    for line in h_lines:
        draw.text((32, y_head), line, font=h_font, fill=0, anchor="lt")
        y_head += h_line_h

    # --- Hauptkarte mit gut lesbarem Text ---
    card_top = max(210, y_head + 14)
    card_bottom = 602
    draw.rounded_rectangle(
        (32, card_top, 568, card_bottom),
        radius=12,
        fill=246,
        outline=0,
        width=2,
    )

    detail = fact.get("detail", "").strip()
    detail_lines: list[str] = []
    detail_font = load_font(18, bold=True)
    detail_block_h = 0
    if detail:
        detail_lines, detail_font = wrap_multiline(
            draw, detail, max_width=496, max_lines=2, bold=True, sizes=(18, 17, 16)
        )
        d_size = int(getattr(detail_font, "size", 17))
        detail_block_h = 18 + len(detail_lines) * (d_size + 5) + 12

    body_top = card_top + 18
    body_avail_h = (card_bottom - body_top) - detail_block_h - 14
    body_text = fact.get("body", "")

    # Größtmögliche Schrift wählen, die sauber in body_avail_h passt
    chosen_lines: list[str] = []
    chosen_font = load_font(19, bold=False)
    chosen_line_h = 28
    for size in (23, 22, 21, 20, 19, 18):
        line_h = size + 9
        max_lines = max(3, body_avail_h // line_h)
        lines, font = wrap_multiline(
            draw, body_text, max_width=496, max_lines=max_lines, bold=False, sizes=(size,)
        )
        # Prüfen ob nichts abgeschnitten werden musste
        if not (lines and lines[-1].endswith("…")) or size == 18:
            chosen_lines = lines
            chosen_font = font
            chosen_line_h = line_h
            break

    total_body_h = len(chosen_lines) * chosen_line_h
    y_body = body_top + max(0, (body_avail_h - total_body_h) // 2)
    for line in chosen_lines:
        draw.text((52, y_body), line, font=chosen_font, fill=10, anchor="lt")
        y_body += chosen_line_h

    if detail_lines:
        d_size = int(getattr(detail_font, "size", 17))
        d_line_h = d_size + 5
        sep_y = card_bottom - detail_block_h + 2
        draw.line((52, sep_y, 548, sep_y), fill=165, width=1)
        y_det = sep_y + 12
        for line in detail_lines:
            draw.text((52, y_det), line, font=detail_font, fill=25, anchor="lt")
            y_det += d_line_h

    # --- Unterer Bereich: Quellen-Info links + großer QR-Code rechts ---
    draw.line((32, 620, 568, 620), fill=140, width=1)

    fact_url = fact.get("url", "").strip()
    qr_img = build_qr_image(fact_url, max_px=138) if fact_url else None
    if qr_img is not None:
        qr_w, qr_h = qr_img.size
        qr_x = 568 - qr_w
        qr_y = 634 + max(0, (140 - qr_h) // 2)
        img.paste(qr_img, (qr_x, qr_y))
        draw.rectangle((qr_x - 1, qr_y - 1, qr_x + qr_w, qr_y + qr_h), outline=150, width=1)
        left_max_w = qr_x - 32 - 20
    else:
        left_max_w = 536

    draw.text((32, 638), "MEHR DAZU LESEN", font=load_font(19, bold=True), fill=0, anchor="lt")
    source_label = fact.get("source_label") or "Wien Geschichte Wiki"
    src_lines, src_font = wrap_multiline(
        draw, source_label, max_width=left_max_w, max_lines=1, bold=False, sizes=(18, 17, 16)
    )
    if src_lines:
        draw.text((32, 668), src_lines[0], font=src_font, fill=35, anchor="lt")

    host = urlparse(fact_url).netloc.removeprefix("www.") if fact_url else ""
    if host:
        host_lines, host_font = wrap_multiline(
            draw, host, max_width=left_max_w, max_lines=1, bold=False, sizes=(16, 15, 14)
        )
        if host_lines:
            draw.text((32, 694), host_lines[0], font=host_font, fill=80, anchor="lt")

    draw.text(
        (32, 754),
        "Taste drücken → zurück zum Wetter",
        font=load_font(16, bold=False),
        fill=85,
        anchor="lt",
    )

    return img


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Erzeugt die tägliche 600x800 Wien-Fun-Fact-Seite für den Kindle Keyboard."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Erzeugt ein Vorschaubild ohne Internetverbindung.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Erzeugt das Bild auch dann neu, wenn für heute bereits ein Fact hochgeladen wurde.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help="Zielpfad für das PNG-Bild (Standard: output/fact.png).",
    )
    args = parser.parse_args()

    tz = ZoneInfo(TIMEZONE)
    now = datetime.now(tz)
    today_iso = now.strftime("%Y-%m-%d")

    if not args.demo and not args.force and remote_fact_is_today(today_iso):
        # Alte lokale Ausgabedateien entfernen, damit upload_ftp.py sie nicht unnötig hochlädt
        for stale in (args.output, DATE_STAMP_PATH):
            if stale.exists():
                stale.unlink()
        print(f"Wien-Fact für {today_iso} bereits online aktuell – überspringe.")
        return

    args.output.parent.mkdir(parents=True, exist_ok=True)
    fact = resolve_vienna_fact(now, demo=args.demo)
    img = render_fact_image(fact, now)
    img.save(args.output, format="PNG")
    DATE_STAMP_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATE_STAMP_PATH.write_text(f"{today_iso}\n", encoding="utf-8")
    print(f"Gespeichert: {args.output} ({today_iso}: {fact.get('headline', '')})")


if __name__ == "__main__":
    main()
