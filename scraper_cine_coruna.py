"""
Scraper para Cine Coruña (Cines Cantones + Cinesa Marineda).
Genera `cartelera.json` centrado solo en cartelera y sesiones.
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
    txt = re.sub(r"\b(vose|vo|esp|3d|atmos|imax|dolby)\b", "", txt, flags=re.I)
    txt = re.sub(r"[^a-z0-9]+", " ", txt).strip()
    return txt


def detect_lang(text: str) -> str:
    if re.search(r"\b(vose|v\.o\.s\.e\.|subtitulada|versión original|version original)\b", text, re.I):
        return "VOSE"
    return "ESP"


def is_valid_cinema_time(time_str: str) -> bool:
    parts = time_str.split(":")
    if len(parts) != 2:
        return False
    hh, mm = int(parts[0]), int(parts[1])
    if hh == 0 and mm == 0:
        return False
    return (11 <= hh <= 23) or (hh in (1, 2) and mm >= 15)


def extract_sessions_from_block(block_html: str, default_day: str) -> list[dict[str, Any]]:
    clean_text = html_lib.unescape(re.sub(r"<[^>]+>", " ", block_html))
    clean_text = re.sub(r"\s+", " ", clean_text)

    candidates = re.findall(r"\b([012]?\d)[:.h]([0-5]\d)\b", block_html, flags=re.I)
    sessions: list[dict[str, Any]] = []
    seen_times: set[str] = set()

    for hh_raw, mm_raw in candidates:
        hh, mm = int(hh_raw), int(mm_raw)
        if hh > 23 or mm > 59:
            continue
        norm_t = f"{hh:02d}:{mm:02d}"
        if not is_valid_cinema_time(norm_t) or norm_t in seen_times:
            continue
        seen_times.add(norm_t)

        sala_match = re.search(r"(?:sala|auditorio|screen)\s*([0-9]{1,2}|[a-z0-9-]+)", clean_text, re.I)
        sala = f"SALA {sala_match.group(1).upper()}" if sala_match else "—"

        raw_pat = re.escape(hh_raw) + r"[:.h]" + re.escape(mm_raw)
        ctx_match = re.search(rf".{{0,40}}\b{raw_pat}\b.{{0,40}}", clean_text, flags=re.I)
        ctx = ctx_match.group(0) if ctx_match else clean_text

        sessions.append(
            {
                "day": default_day,
                "time": norm_t,
                "lang": detect_lang(ctx),
                "sala": sala,
            }
        )

    sessions.sort(key=lambda s: s["time"])
    return sessions[:12]


def http_get_text(url: str, timeout: int = 20) -> str | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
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


def parse_cantones_html(html: str) -> list[dict[str, Any]]:
    movies_by_key: dict[str, dict[str, Any]] = {}
    today_iso = dt.date.today().isoformat()

    scripts = re.findall(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        flags=re.I | re.S,
    )

    def _collect_ld(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                _collect_ld(item)
            return
        if not isinstance(obj, dict):
            return

        obj_type = str(obj.get("@type") or "").lower()
        if obj_type in ("movie", "screeningevent", "event"):
            name = obj.get("name")
            if not name and isinstance(obj.get("workPresented"), dict):
                name = obj["workPresented"].get("name")
            if isinstance(name, str) and name.strip():
                title = html_lib.unescape(re.sub(r"\s+", " ", name)).strip()
                key = normalize_title(title)
                if key:
                    entry = movies_by_key.setdefault(
                        key,
                        {
                            "title": title,
                            "cinema": "cantones",
                            "trailerUrl": f"https://www.youtube.com/results?search_query={urllib.parse.quote(title + ' trailer VOSE')}",
                            "sessions": [],
                        },
                    )
                    start_raw = str(obj.get("startDate") or "")
                    m_dt = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", start_raw)
                    if m_dt:
                        day_iso, time_hhmm = m_dt.group(1), m_dt.group(2)
                        if is_valid_cinema_time(time_hhmm):
                            desc = json.dumps(obj, ensure_ascii=False)
                            session = {
                                "day": day_iso,
                                "time": time_hhmm,
                                "lang": detect_lang(f"{title} {desc}"),
                                "sala": "—",
                            }
                            if not any(
                                s["day"] == session["day"]
                                and s["time"] == session["time"]
                                and s["lang"] == session["lang"]
                                for s in entry["sessions"]
                            ):
                                entry["sessions"].append(session)

        for v in obj.values():
            _collect_ld(v)

    for raw_json in scripts:
        try:
            parsed = json.loads(html_lib.unescape(raw_json).strip())
            _collect_ld(parsed)
        except Exception:
            continue

    result: list[dict[str, Any]] = []
    for entry in movies_by_key.values():
        entry["sessions"].sort(key=lambda s: (s["day"], s["time"]))
        entry["sessions"] = entry["sessions"][:40]
        result.append(entry)

    if result:
        return result

    seen: set[str] = set()
    fallback: list[dict[str, Any]] = []
    card_matches = list(
        re.finditer(
            r'<(?:article|div|li)[^>]*class="[^"]*(?:movie|pelicula|film|card|item)[^"]*"[^>]*>(.*?)</(?:article|div|li)>',
            html,
            flags=re.I | re.S,
        )
    )
    for m in card_matches:
        block = m.group(1)
        t_match = re.search(r"<h[1-5][^>]*>(.*?)</h[1-5]>", block, flags=re.I | re.S)
        if not t_match:
            continue
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", t_match.group(1))).strip()
        title = re.sub(r"\s+", " ", title)
        key = normalize_title(title)
        if not key or len(key) < 2 or key in seen:
            continue
        seen.add(key)
        fallback.append(
            {
                "title": title,
                "cinema": "cantones",
                "trailerUrl": f"https://www.youtube.com/results?search_query={urllib.parse.quote(title + ' trailer VOSE')}",
                "sessions": extract_sessions_from_block(block, today_iso),
            }
        )
    return fallback


def _walk_json_for_showtimes(obj: Any, today_iso: str, found: dict[str, list[dict[str, Any]]]) -> None:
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
    return {"duration": duration, "synopsis": overview, "trailerEmbed": embed}


def fetch_rotten_tomatoes(title: str, api_key: str | None) -> int | None:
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
                trailerUrl=entry.get("trailerUrl")
                or f"https://www.youtube.com/results?search_query={urllib.parse.quote(entry['title'] + ' trailer VOSE')}",
            )
        unified[key].sessions[entry["cinema"]].extend(entry.get("sessions") or [])

    movies_out: list[dict[str, Any]] = []
    for idx, m in enumerate(unified.values(), start=1):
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
