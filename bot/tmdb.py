"""
TMDB (The Movie Database) helper.

Two parts:

1. Pure functions (``parse_title``, ``detect_quality``, ``build_caption``)
   that turn a messy file name such as
   ``Avengers.Endgame.2019.1080p.BluRay.x264.mkv`` into a clean title/year and
   a nice poster caption.  They need no network and are unit-tested.
2. ``TMDBClient``, a small async client that searches TMDB and returns the
   poster, rating, genres and story of a movie.

TMDB terms: the free API is meant for NON-commercial use and requires
attribution.  Every caption built here ends with the required notice.  If you
earn money with the bot, you need a commercial agreement with TMDB.
"""

from __future__ import annotations

import html
import json
import logging
import re
from typing import Optional, Tuple

log = logging.getLogger("autofilter.tmdb")

API = "https://api.themoviedb.org/3"
IMAGE = "https://image.tmdb.org/t/p/w500"
ATTRIBUTION = "<i>This product uses the TMDB API but is not endorsed or certified by TMDB.</i>"

_YEAR = re.compile(r"(?<!\d)((?:19[2-9]|20[0-4])\d)(?!\d)")
_EPISODE = re.compile(r"\bs\d{1,2}\s?e\d{1,3}\b", re.I)
_QUALITY_CUT = re.compile(
    r"\b(480p|576p|720p|1080p|2160p|4k|web[ -]?dl|webrip|bluray|brrip|bdrip|hdrip|"
    r"hdtc|hdcam|dvdrip|x264|x265|hevc|h264|h265|10bit|hdr)\b", re.I)
_QUALITY_FIND = re.compile(
    r"(480p|576p|720p|1080p|2160p|4k|web[ -]?dl|webrip|blu-?ray|brrip|bdrip|hdrip|"
    r"hdtc|hdcam|dvdrip|hevc|x265)", re.I)


def parse_title(file_name: str) -> Optional[Tuple[str, Optional[int]]]:
    """
    Extract ``(title, year)`` from a file name.  ``year`` may be ``None``.
    Returns ``None`` for TV episodes (S01E02) or when no title is found.
    """
    name = re.sub(r"\.(mkv|mp4|avi|mov|webm|m4v|ts)$", "", file_name or "", flags=re.I)
    if _EPISODE.search(name.replace(".", " ").replace("_", " ")):
        return None
    name = re.sub(r"^(\s*[\[\(][^\]\)]*[\]\)]\s*)+", "", name)     # leading [Site] tags
    name = name.replace(".", " ").replace("_", " ")
    year = None
    # Use the LAST year in the name, so titles such as "2012 (2009)" still work.
    matches = [m for m in _YEAR.finditer(name) if m.start() > 0]
    match = matches[-1] if matches else None
    if match:
        year = int(match.group(1))
        name = name[:match.start()]
    else:
        cut = _QUALITY_CUT.search(name)
        if cut:
            name = name[:cut.start()]
    title = re.sub(r"[\[\(\{].*", "", name)                          # drop trailing tags
    title = re.sub(r"\s+", " ", title.replace("-", " ")).strip(" -")
    return (title, year) if len(title) >= 2 else None


def detect_quality(file_name: str) -> str:
    """Return a short quality label such as '1080p BluRay', or ''."""
    found = []
    for m in _QUALITY_FIND.finditer(file_name or ""):
        tag = m.group(1).upper() if m.group(1).lower() in ("hevc", "x265", "4k") else m.group(1)
        if tag.lower() not in [f.lower() for f in found]:
            found.append(tag)
    return " ".join(found[:3])


class TMDBClient:
    """Minimal async TMDB client (search + details)."""

    def __init__(self, api_key: str, language: str = "en-US") -> None:
        self.api_key = api_key
        self.language = language
        self.last_error = ""          # Human readable reason of the last failure.

    async def _get(self, path: str, **params) -> Optional[dict]:
        import aiohttp  # Imported here so the pure helpers work without it.

        headers = {}
        # A v4 "Read Access Token" is a long JWT and goes into a header; the
        # short v3 key goes into the query string.
        if self.api_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            params["api_key"] = self.api_key
        params["language"] = self.language
        self.last_error = ""
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{API}{path}", params=params, headers=headers) as resp:
                    if resp.status != 200:
                        log.warning("TMDB %s returned HTTP %s", path, resp.status)
                        self.last_error = ("HTTP 401 - the API key is wrong" if resp.status == 401
                                           else f"HTTP {resp.status}")
                        return None
                    return await resp.json()
        except Exception as exc:
            log.exception("TMDB request failed")
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    async def find_movie(self, title: str, year: Optional[int]) -> Optional[dict]:
        """Search TMDB; return a compact movie dict or ``None``."""
        params = {"query": title}
        if year:
            params["year"] = year
        data = await self._get("/search/movie", **params)
        if (not data or not data.get("results")) and year:
            data = await self._get("/search/movie", query=title)   # retry without year
        if not data or not data.get("results"):
            return None
        hit = data["results"][0]
        details = await self._get(f"/movie/{hit['id']}") or {}
        release = (details.get("release_date") or hit.get("release_date") or "")[:4]
        poster = details.get("poster_path") or hit.get("poster_path")
        return {
            "id": hit["id"],
            "title": details.get("title") or hit.get("title") or title,
            "year": release,
            "rating": round(details.get("vote_average") or hit.get("vote_average") or 0, 1),
            "genres": [g["name"] for g in details.get("genres", [])][:3],
            "runtime": details.get("runtime") or 0,
            "overview": details.get("overview") or hit.get("overview") or "",
            "poster_url": f"{IMAGE}{poster}" if poster else "",
        }


def build_caption(movie: Optional[dict], fallback_title: str, quality: str, size: str) -> str:
    """Poster caption (HTML).  Telegram limits photo captions to 1024 chars."""
    esc = html.escape
    if movie:
        head = f"🎬 <b>{esc(movie['title'])}</b>" + (f" ({esc(movie['year'])})" if movie["year"] else "")
        lines = [head, ""]
        if movie["rating"]:
            lines.append(f"⭐ <b>Rating:</b> {movie['rating']}/10")
        if movie["genres"]:
            lines.append(f"🎭 <b>Genre:</b> {esc(', '.join(movie['genres']))}")
        if movie["runtime"]:
            lines.append(f"⏱ <b>Runtime:</b> {movie['runtime'] // 60}h {movie['runtime'] % 60}m")
    else:
        lines = [f"🎬 <b>{esc(fallback_title)}</b>", ""]
    if quality:
        lines.append(f"📺 <b>Quality:</b> {esc(quality)}")
    if size:
        lines.append(f"💾 <b>Size:</b> {esc(size)}")
    footer = "\n\n👇 Tap <b>Get File</b> to receive it.\n\n" + ATTRIBUTION
    story = ""
    if movie and movie["overview"]:
        room = 1024 - len("\n".join(lines)) - len(footer) - 40
        if room > 80:
            overview = movie["overview"]
            overview = overview if len(overview) <= room else overview[:room].rsplit(" ", 1)[0] + "…"
            story = f"\n\n📝 {esc(overview)}"
    return "\n".join(lines) + story + footer


def cache_key(title: str, year: Optional[int]) -> str:
    return f"{title.lower()}|{year or ''}"


def dumps(movie: Optional[dict]) -> str:
    return json.dumps(movie)
