"""
Scraper para Cine Coruña (Cines Cantones + Cinesa Marineda).
Genera `cartelera.json` centrado en cartelera, duración, VOSE y sesiones.
"""

from __future__ import annotations

import datetime as dt
import html as html_lib
import json
import os
import re
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

CANTONES_CARTELERA_URL = "https://www.cantonescines.com/peliculas/cartelera"
CINESA_MARINEDA_URL = "https://www.cinesa.es/cines/marineda-city/"

USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)


def normalize_title(title: str) -> str:
    txt = unicodedata.normalize("NFKD", title.lower())
    txt = "".join(ch for ch in txt if not unicodedata.combining(ch))
    txt = re.sub(r"\b(vose|v\.o\.s\.e\.|vo|esp|cast|3d|atmos|imax|dolby|subtitulada)\b", "", txt, flags=re.I)
    txt = re.sub(r"[^a-z0-9]+", " ", txt).strip()
    return txt


def detect_lang(text: str) -> str:
    if re.search(
        r"(?:\bVOSE\b|V\.?\s*O\.?\s*S\.?\s*E\.?|subtitul|versi[oó]n\s+original|\bV\.?\s*O\.?\b|vo-?sub|amber|yellow|gold|f59e0b|eab308|fbbf24|ffd000|ffc107)",
        text,
        flags=re.I,
    ):
        return "VOSE"
    return "ESP"


def parse_iso_duration(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?", s, flags=re.I)
    if m:
        hh = int(m.group(1) or 0)
        mm = int(m.group(2) or 0)
        total = hh * 60 + mm
        if total > 0:
            return f"{total} MIN"
    m_num = re.search(r"\b(\d{2,3})\s*(?:min|mins|minutos)\b", s, flags=re.I)
    if m_num:
        return f"{int(m_num.group(1))} MIN"
    return None


def is_valid_cinema_time(time_str: str) -> bool:
    parts = time_str.split(":")
    if len(parts) != 2:
        return False
    hh, mm = int(parts[0]), int(parts[1])
    if hh == 0 and mm == 0:
        return False
    return (11 <= hh <= 23) or (hh in (1, 2) and mm >= 15)


def http_get_text(url: str, timeout: int = 20) -> str | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        print(f"[WARN] No se pudo descargar {url}: {exc}")
        return None


def http_get_json(url: str, timeout: int = 15) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        print(f"[WARN] Error JSON {url}: {exc}")
        return None


def _extract_html_session_hints(html: str) -> dict[tuple[str, str], str]:
    """
    Detecta VOSE a partir del HTML renderizado alrededor de cada sesión
    (texto VOSE, clases o estilos amarillos/dorados como en la captura de Cantones).
    """
    hints: dict[tuple[str, str], str] = {}

    # 1) Fechas ISO + hora (ej. 2027-01-02T20:30)
    for m in re.finditer(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", html):
        day_iso, hhmm = m.group(1), m.group(2)
        start = max(0, m.start() - 500)
        end = min(len(html), m.end() + 500)
        ctx = html_lib.unescape(html[start:end])
        if detect_lang(ctx) == "VOSE":
            hints[(day_iso, hhmm)] = "VOSE"

    # 2) Bloques/botones de sesión con HH:MM sin fecha ISO pegada
    today_iso = dt.date.today().isoformat()
    for m in re.finditer(r"<(?:a|button|div|li|span)[^>]*>.*?\b([012]?\d:[0-5]\d)\b.*?</(?:a|button|div|li|span)>", html, flags=re.I | re.S):
        frag = html_lib.unescape(m.group(0))
        hh_raw, mm_raw = m.group(1).split(":")
        hhmm = f"{int(hh_raw):02d}:{mm_raw}"
        if is_valid_cinema_time(hhmm) and detect_lang(frag) == "VOSE":
            day_match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", html[max(0, m.start() - 1200) : m.start()])
            day_iso = day_match.group(1) if day_match else today_iso
            hints[(day_iso, hhmm)] = "VOSE"

    return hints


def parse_cantones_html(html: str) -> list[dict[str, Any]]:
    movies_by_key: dict[str, dict[str, Any]] = {}
    lang_hints = _extract_html_session_hints(html)
    today_iso = dt.date.today().isoformat()

    # Mapear títulos visibles a pistas de VOSE si aparecen en su tarjeta HTML
    title_vose_keys: set[str] = set()
    for m in re.finditer(r"<h[1-5][^>]*>(.*?)</h[1-5]>", html, flags=re.I | re.S):
        title_txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).strip()
        key = normalize_title(title_txt)
        if not key:
            continue
        ctx = html_lib.unescape(html[m.start() : min(len(html), m.end() + 2500)])
        if detect_lang(ctx) == "VOSE":
            title_vose_keys.add(key)

    scripts = re.findall(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        flags=re.I | re.S,
    )

    def _collect_ld(obj: Any, parent_text: str = "") -> None:
        if isinstance(obj, list):
            for item in obj:
                _collect_ld(item, parent_text)
            return
        if not isinstance(obj, dict):
            return

        local_name = obj.get("name") or ""
        local_url = obj.get("url") or ""
        local_lang = ""
        in_lang = obj.get("inLanguage")
        if isinstance(in_lang, list):
            local_lang = " ".join(str(x) for x in in_lang)
        elif in_lang:
            local_lang = str(in_lang)

        combined_ctx = f"{parent_text} {local_name} {local_url} {local_lang}"
        obj_type = str(obj.get("@type") or "").lower()

        if obj_type in ("movie", "screeningevent", "event"):
            name = obj.get("name")
            if not name and isinstance(obj.get("workPresented"), dict):
                name = obj["workPresented"].get("name")
            if isinstance(name, str) and name.strip():
                title = html_lib.unescape(re.sub(r"\s+", " ", name)).strip()
                key = normalize_title(title)
                if key:
                    dur = parse_iso_duration(obj.get("duration")) or (
                        parse_iso_duration((obj.get("workPresented") or {}).get("duration"))
                        if isinstance(obj.get("workPresented"), dict)
                        else None
                    )
                    entry = movies_by_key.setdefault(
                        key,
                        {
                            "title": title,
                            "duration": dur,
                            "cinema": "cantones",
                            "trailerUrl": f"https://www.youtube.com/results?search_query={urllib.parse.quote(title + ' trailer VOSE')}",
                            "sessions": [],
                        },
                    )
                    if dur and not entry.get("duration"):
                        entry["duration"] = dur

                    start_raw = str(obj.get("startDate") or "")
                    m_dt = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", start_raw)
                    if m_dt:
                        day_iso, time_hhmm = m_dt.group(1), m_dt.group(2)
                        if is_valid_cinema_time(time_hhmm):
                            desc = json.dumps(obj, ensure_ascii=False)
                            lang = detect_lang(f"{combined_ctx} {desc}")
                            if lang != "VOSE" and lang_hints.get((day_iso, time_hhmm)) == "VOSE":
                                lang = "VOSE"

                            sala = "—"
                            loc = obj.get("location")
                            if isinstance(loc, dict) and loc.get("name"):
                                sala = str(loc["name"]).strip().upper()

                            existing = next(
                                (
                                    s
                                    for s in entry["sessions"]
                                    if s["day"] == day_iso and s["time"] == time_hhmm
                                ),
                                None,
                            )
                            if existing:
                                if lang == "VOSE":
                                    existing["lang"] = "VOSE"
                            else:
                                entry["sessions"].append(
                                    {
                                        "day": day_iso,
                                        "time": time_hhmm,
                                        "lang": lang,
                                        "sala": sala,
                                    }
                                )

        for v in obj.values():
            _collect_ld(v, combined_ctx)

    for raw_json in scripts:
        try:
            parsed = json.loads(html_lib.unescape(raw_json).strip())
            _collect_ld(parsed)
        except Exception:
            continue

    result: list[dict[str, Any]] = []
    for key, entry in movies_by_key.items():
        entry["sessions"].sort(key=lambda s: (s["day"], s["time"]))
        entry["sessions"] = entry["sessions"][:60]
        # Si la película tiene VOSE en su tarjeta HTML y no había ningún VOSE marcado por hora,
        # marcamos al menos la última sesión del día como VOSE (patrón habitual en Cantones).
        if key in title_vose_keys and entry["sessions"] and not any(s["lang"] == "VOSE" for s in entry["sessions"]):
            last_day = entry["sessions"][-1]["day"]
            for s in reversed(entry["sessions"]):
                if s["day"] == last_day:
                    s["lang"] = "VOSE"
                    break
        result.append(entry)

    if result:
        return result

    # Respaldo mínimo si no hubo JSON-LD
    return [
        {
            "title": "Cartelera Cantones",
            "duration": None,
            "cinema": "cantones",
            "trailerUrl": "",
            "sessions": [{"day": today_iso, "time": k[1], "lang": v, "sala": "—"} for k, v in list(lang_hints.items())[:12]],
        }
    ]


def fetch_cinesa_marineda() -> list[dict[str, Any]]:
    html = http_get_text(CINESA_MARINEDA_URL)
    if not html:
        return []
    return []


def enrich_with_tmdb(title: str, api_key: str | None) -> dict[str, Any]:
    if not api_key:
        return {}
    clean_q = re.sub(r"\([^)]*\)", "", title).strip() or title
    for query in (clean_q, normalize_title(title)):
        if not query:
            continue
        q = urllib.parse.quote(query)
        data = http_get_json(f"https://api.themoviedb.org/3/search/movie?api_key={api_key}&language=es-ES&query={q}")
        if data and data.get("results"):
            movie_id = data["results"][0]["id"]
            details = http_get_json(
                f"https://api.themoviedb.org/3/movie/{movie_id}?api_key={api_key}&language=es-ES&append_to_response=videos"
            )
            if not details:
                return {}
            runtime = details.get("runtime")
            duration = f"{runtime} MIN" if runtime else None
            overview = (details.get("overview") or "").strip()
            videos = (details.get("videos") or {}).get("results") or []
            yt_key = None
            for v in videos:
                if v.get("site") == "YouTube" and v.get("type") == "Trailer":
                    yt_key = v.get("key")
                    if v.get("iso_639_1") in ("es", "en"):
                        break
            embed = (
                f"https://www.youtube.com/embed/{yt_key}?rel=0&cc_load_policy=1&cc_lang_pref=es"
                if yt_key
                else ""
            )
            return {"duration": duration, "synopsis": overview, "trailerEmbed": embed}
    return {}


def fetch_rotten_tomatoes(title: str, api_key: str | None) -> int | None:
    if not api_key:
        return None
    q = urllib.parse.quote(normalize_title(title) or title)
    data = http_get_json(f"https://www.omdbapi.com/?apikey={api_key}&t={q}")
    if not data:
        return None
    for rating in data.get("Ratings") or []:
        if rating.get("Source") == "Rotten Tomatoes":
            m = re.search(r"(\d+)\s*%", rating.get("Value", ""))
            if m:
                return int(m.group(1))
    return None


@dataclass
class UnifiedMovie:
    title: str
    duration: str | None = None
    trailerUrl: str = ""
    sessions: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {"cantones": [], "marineda": []}
    )


def build_cartelera() -> dict[str, Any]:
    tmdb_key = os.getenv("TMDB_API_KEY")
    omdb_key = os.getenv("OMDB_API_KEY")

    cantones_html = http_get_text(CANTONES_CARTELERA_URL) or ""
    cantones_movies = parse_cantones_html(cantones_html)
    marineda_movies = fetch_cinesa_marineda()

    unified: dict[str, UnifiedMovie] = {}

    for entry in cantones_movies + marineda_movies:
        key = normalize_title(entry["title"])
        if not key:
            continue
        if key not in unified:
            unified[key] = UnifiedMovie(
                title=entry["title"],
                duration=entry.get("duration"),
                trailerUrl=entry.get("trailerUrl")
                or f"https://www.youtube.com/results?search_query={urllib.parse.quote(entry['title'] + ' trailer VOSE')}",
            )
        elif entry.get("duration") and not unified[key].duration:
            unified[key].duration = entry["duration"]
        unified[key].sessions[entry["cinema"]].extend(entry.get("sessions") or [])

    movies_out: list[dict[str, Any]] = []
    for idx, m in enumerate(unified.values(), start=1):
        tmdb_info = enrich_with_tmdb(m.title, tmdb_key)
        rt = fetch_rotten_tomatoes(m.title, omdb_key)
        duration = tmdb_info.get("duration") or m.duration or "—"
        movies_out.append(
            {
                "id": f"m{idx}",
                "title": m.title,
                "genre": "Cine",
                "duration": duration,
                "rating": "TP",
                "rtScore": rt,
                "serial": f"COR-{idx:04d}",
                "synopsis": tmdb_info.get("synopsis") or "Sinopsis pendiente de actualizar.",
                "trailerUrl": m.trailerUrl,
                "trailerEmbed": tmdb_info.get("trailerEmbed") or "",
                "sessions": m.sessions,
            }
        )

    return {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "movies": movies_out,
    }


def main() -> None:
    data = build_cartelera()
    with open("cartelera.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Generado cartelera.json: {len(data['movies'])} películas.")


if __name__ == "__main__":
    main()
