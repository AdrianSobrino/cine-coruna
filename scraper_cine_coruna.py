"""
Scraper para Cine Coruña (Cines Cantones + Cinesa Marineda).
Genera un archivo `cartelera.json` unificado y enriquecido con:
- Sesiones por cine y detección de VOSE
- Próximos estrenos
- Duración y sinopsis (vía TMDB si hay TMDB_API_KEY)
- Búsqueda de tráiler VOSE en YouTube
- Puntuación de Rotten Tomatoes (vía OMDb si hay OMDB_API_KEY, o None si no existe)

Uso:
  TMDB_API_KEY=... OMDB_API_KEY=... python scraper_cine_coruna.py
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
CANTONES_PROXIMAMENTE_URL = "https://www.cantonescines.com/peliculas/proximamente"
CINESA_MARINEDA_URL = "https://www.cinesa.es/cines/marineda-city/"

USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)


def normalize_title(title: str) -> str:
    """Normaliza un título para agrupar películas entre cines."""
    txt = unicodedata.normalize("NFKD", title.lower())
    txt = "".join(ch for ch in txt if not unicodedata.combining(ch))
    txt = re.sub(r"\b(vose|vo|esp|3d|atmos|imax|dolby)\b", "", txt, flags=re.I)
    txt = re.sub(r"[^a-z0-9]+", " ", txt).strip()
    return txt


def detect_lang(text: str) -> str:
    """Detecta si una sesión es VOSE o ESP."""
    if re.search(r"\b(vose|v\.o\.s\.e\.|subtitulada|versión original|version original)\b", text, re.I):
        return "VOSE"
    return "ESP"


def is_valid_cinema_time(time_str: str) -> bool:
    """Filtra horas típicas de ruido/widgets (como 00:00 o 01:00 aislados)."""
    parts = time_str.split(":")
    if len(parts) != 2:
        return False
    hh, mm = int(parts[0]), int(parts[1])
    if hh == 0 and mm == 0:
        return False
    # Horario habitual de salas (incluye sesiones nocturnas hasta las 01:59)
    return (11 <= hh <= 23) or (hh in (1, 2) and mm >= 15)


def extract_sessions_from_block(block_html: str, default_day: str) -> list[dict[str, Any]]:
    """Extrae sesiones (día, hora, idioma, sala) dentro del bloque HTML de una película."""
    clean_text = html_lib.unescape(re.sub(r"<[^>]+>", " ", block_html))
    clean_text = re.sub(r"\s+", " ", clean_text)

    candidates = re.findall(r"\b([012]?\d:[0-5]\d)\b", block_html)
    sessions: list[dict[str, Any]] = []
    seen_times: set[str] = set()

    for raw_t in candidates:
        hh, mm = map(int, raw_t.split(":"))
        if hh > 23 or mm > 59:
            continue
        norm_t = f"{hh:02d}:{mm:02d}"
        if not is_valid_cinema_time(norm_t) or norm_t in seen_times:
            continue
        seen_times.add(norm_t)

        # Busca pista de sala cerca de la hora si existe
        sala_match = re.search(r"(?:sala|auditorio|screen)\s*([0-9]{1,2}|[a-z0-9-]+)", clean_text, re.I)
        sala = f"SALA {sala_match.group(1).upper()}" if sala_match else "—"

        # Detecta idioma mirando contexto cercano a la hora
        ctx_match = re.search(rf".{{0,40}}\b{re.escape(raw_t)}\b.{{0,40}}", clean_text)
        ctx = ctx_match.group(0) if ctx_match else clean_text
        lang = detect_lang(ctx)

        sessions.append(
            {
                "day": default_day,
                "time": norm_t,
                "lang": lang,
                "sala": sala,
            }
        )

    sessions.sort(key=lambda s: s["time"])
    return sessions[:12]


def http_get_text(url: str, timeout: int = 20) -> str | None:
    """Descarga HTML de forma segura con manejo de errores."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return raw.decode("utf-8", errors="replace")
    except Exception as exc:
        print(f"[WARN] No se pudo descargar {url}: {exc}")
        return None


def http_get_json(url: str, timeout: int = 15) -> dict[str, Any] | None:
    """Descarga JSON de una API pública."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        print(f"[WARN] Error JSON {url}: {exc}")
        return None


def parse_cantones_html(html: str, is_upcoming: bool = False) -> list[dict[str, Any]]:
    """
    Parser heurístico para Cantones Cines.
    Intenta acotar cada película a su propio bloque HTML para no mezclar horarios.
    """
    movies: list[dict[str, Any]] = []
    today_iso = dt.date.today().isoformat()

    # Intenta dividir por tarjetas/artículos si existen
    card_matches = list(
        re.finditer(
            r'<(?:article|div|li)[^>]*class="[^"]*(?:movie|pelicula|film|card|item)[^"]*"[^>]*>(.*?)</(?:article|div|li)>',
            html,
            flags=re.I | re.S,
        )
    )

    seen: set[str] = set()

    if card_matches:
        for m in card_matches:
            block = m.group(1)
            t_match = re.search(
                r'<h[1-5][^>]*>(.*?)</h[1-5]>',
                block,
                flags=re.I | re.S,
            )
            if not t_match:
                continue
            title = html_lib.unescape(re.sub(r"<[^>]+>", "", t_match.group(1))).strip()
            title = re.sub(r"\s+", " ", title)
            key = normalize_title(title)
            if not key or len(key) < 2 or key in seen:
                continue
            seen.add(key)

            item: dict[str, Any] = {
                "title": title,
                "cinema": "cantones",
                "duration": None,
                "synopsis": "",
                "rtScore": None,
                "trailerUrl": f"https://www.youtube.com/results?search_query={urllib.parse.quote(title + ' trailer VOSE')}",
                "trailerEmbed": "",
            }
            if is_upcoming:
                item["release"] = "PRÓXIMAMENTE"
            else:
                item["sessions"] = extract_sessions_from_block(block, today_iso)
            movies.append(item)

    if movies:
        return movies

    # Fallback a títulos si no se detectan tarjetas claras
    title_matches = re.findall(
        r'<h[234][^>]*class="[^"]*(?:title|pelicula|movie|film)[^"]*"[^>]*>(.*?)</h[234]>',
        html,
        flags=re.I | re.S,
    )
    for raw_title in title_matches:
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
        title = re.sub(r"\s+", " ", title)
        key = normalize_title(title)
        if not key or len(key) < 2 or key in seen:
            continue
        seen.add(key)

        item = {
            "title": title,
            "cinema": "cantones",
            "duration": None,
            "synopsis": "",
            "rtScore": None,
            "trailerUrl": f"https://www.youtube.com/results?search_query={urllib.parse.quote(title + ' trailer VOSE')}",
            "trailerEmbed": "",
        }
        if is_upcoming:
            item["release"] = "PRÓXIMAMENTE"
        else:
            item["sessions"] = []
        movies.append(item)
    return movies


def _walk_json_for_showtimes(obj: Any, today_iso: str, found: dict[str, list[dict[str, Any]]]) -> None:
    """Recorre estructuras JSON embebidas buscando títulos y horas de sesión."""
    if isinstance(obj, dict):
        title = obj.get("title") or obj.get("name")
        showtimes = obj.get("showtimes") or obj.get("sessions") or obj.get("performances")
        if isinstance(title, str) and isinstance(showtimes, list):
            key = normalize_title(title)
            if key:
                for st in showtimes:
                    if isinstance(st, dict):
                        t_raw = str(st.get("time") or st.get("startTime") or st.get("hour") or "")
                        m = re.search(r"\b([012]?\d:[0-5]\d)\b", t_raw)
                        if m:
                            hh, mm = map(int, m.group(1).split(":"))
                            norm_t = f"{hh:02d}:{mm:02d}"
                            if is_valid_cinema_time(norm_t):
                                day = str(st.get("day") or st.get("date") or today_iso)[:10]
                                desc = json.dumps(st, ensure_ascii=False)
                                found.setdefault(key, []).append(
                                    {
                                        "day": day,
                                        "time": norm_t,
                                        "lang": detect_lang(desc),
                                        "sala": str(st.get("screen") or st.get("auditorium") or "—"),
                                    }
                                )
        for v in obj.values():
            _walk_json_for_showtimes(v, today_iso, found)
    elif isinstance(obj, list):
        for item in obj:
            _walk_json_for_showtimes(item, today_iso, found)


def fetch_cinesa_marineda() -> list[dict[str, Any]]:
    """
    Intenta leer Cinesa Marineda y extraer sesiones si están presentes en __NEXT_DATA__.
    """
    html = http_get_text(CINESA_MARINEDA_URL)
    if not html:
        return []

    today_iso = dt.date.today().isoformat()
    next_data = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        html,
        flags=re.S,
    )
    results: list[dict[str, Any]] = []
    if next_data:
        try:
            payload = json.loads(next_data.group(1))
            showtimes_by_key: dict[str, list[dict[str, Any]]] = {}
            _walk_json_for_showtimes(payload, today_iso, showtimes_by_key)

            raw_str = json.dumps(payload)
            titles = sorted(set(re.findall(r'"title"\s*:\s*"([^"]{2,80})"', raw_str)))
            for t in titles[:25]:
                if any(w in t.lower() for w in ("cookie", "cinesa", "marineda", "privacidad")):
                    continue
                key = normalize_title(t)
                sessions = showtimes_by_key.get(key, [])
                if sessions:
                    results.append(
                        {
                            "title": html_lib.unescape(t),
                            "cinema": "marineda",
                            "sessions": sessions[:12],
                        }
                    )
        except Exception as exc:
            print(f"[WARN] No se pudo parsear __NEXT_DATA__ de Cinesa: {exc}")
    return results


def enrich_with_tmdb(title: str, api_key: str | None) -> dict[str, Any]:
    """Consulta TMDB para duración, sinopsis y tráiler (priorizando VOSE/VO)."""
    if not api_key:
        return {}
    q = urllib.parse.quote(title)
    data = http_get_json(f"https://api.themoviedb.org/3/search/movie?api_key={api_key}&language=es-ES&query={q}")
    if not data or not data.get("results"):
        return {}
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
    return {
        "duration": duration,
        "synopsis": overview,
        "trailerEmbed": embed,
    }


def fetch_rotten_tomatoes(title: str, api_key: str | None) -> int | None:
    """Obtiene el % de Rotten Tomatoes vía OMDb si existe; si no, devuelve None."""
    if not api_key:
        return None
    q = urllib.parse.quote(title)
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
    synopsis: str = ""
    rtScore: int | None = None
    trailerUrl: str = ""
    trailerEmbed: str = ""
    sessions: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {"cantones": [], "marineda": []}
    )


def build_cartelera() -> dict[str, Any]:
    tmdb_key = os.getenv("TMDB_API_KEY")
    omdb_key = os.getenv("OMDB_API_KEY")

    cantones_html = http_get_text(CANTONES_CARTELERA_URL) or ""
    proximamente_html = http_get_text(CANTONES_PROXIMAMENTE_URL) or ""

    cantones_movies = parse_cantones_html(cantones_html, is_upcoming=False)
    marineda_movies = fetch_cinesa_marineda()
    upcoming_raw = parse_cantones_html(proximamente_html, is_upcoming=True)

    unified: dict[str, UnifiedMovie] = {}

    for entry in cantones_movies + marineda_movies:
        key = normalize_title(entry["title"])
        if not key:
            continue
        if key not in unified:
            unified[key] = UnifiedMovie(
                title=entry["title"],
                trailerUrl=entry.get("trailerUrl")
                or f"https://www.youtube.com/results?search_query={urllib.parse.quote(entry['title'] + ' trailer VOSE')}",
            )
        cinema = entry["cinema"]
        unified[key].sessions[cinema].extend(entry.get("sessions") or [])

    movies_out: list[dict[str, Any]] = []
    for idx, (key, m) in enumerate(unified.items(), start=1):
        tmdb_info = enrich_with_tmdb(m.title, tmdb_key)
        rt = fetch_rotten_tomatoes(m.title, omdb_key)
        movies_out.append(
            {
                "id": f"m{idx}",
                "title": m.title,
                "genre": "Cine",
                "duration": tmdb_info.get("duration") or "—",
                "rating": "TP",
                "rtScore": rt,
                "serial": f"COR-{idx:04d}",
                "synopsis": tmdb_info.get("synopsis") or "Sinopsis pendiente de actualizar.",
                "trailerUrl": m.trailerUrl,
                "trailerEmbed": tmdb_info.get("trailerEmbed") or "",
                "sessions": m.sessions,
            }
        )

    upcoming_out: list[dict[str, Any]] = []
    for idx, u in enumerate(upcoming_raw, start=1):
        tmdb_info = enrich_with_tmdb(u["title"], tmdb_key)
        rt = fetch_rotten_tomatoes(u["title"], omdb_key)
        upcoming_out.append(
            {
                "id": f"u{idx}",
                "title": u["title"],
                "release": u.get("release", "PRÓXIMAMENTE"),
                "cinemas": "Cantones",
                "genre": "Estreno",
                "duration": tmdb_info.get("duration") or "—",
                "rating": "TP",
                "rtScore": rt,
                "serial": f"EST-{idx:04d}",
                "synopsis": tmdb_info.get("synopsis") or "Sinopsis disponible próximamente.",
                "trailerUrl": u["trailerUrl"],
                "trailerEmbed": tmdb_info.get("trailerEmbed") or "",
            }
        )

    return {
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "movies": movies_out,
        "upcoming": upcoming_out,
    }


def main() -> None:
    data = build_cartelera()
    with open("cartelera.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(
        f"Generado cartelera.json: {len(data['movies'])} películas, "
        f"{len(data['upcoming'])} próximos estrenos."
    )


if __name__ == "__main__":
    main()
