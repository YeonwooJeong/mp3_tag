#!/usr/bin/env python3
"""Auto-tag MP3 files with title, album, artist, lyrics, and album art.

Sources used:
- MusicBrainz web service
- Apple iTunes Search API (multiple storefronts)
- Deezer public search API
- Bugs public pages for domestic cover art / metadata hints
- Cover Art Archive / provider artwork
- Optional Genius lyrics lookup (when GENIUS_ACCESS_TOKEN is set)

The script is designed for locally owned files and uses public metadata sources.
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import requests
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TIT2, TPE1, TPE2, USLT
from mutagen.mp3 import MP3

MB_BASE = "https://musicbrainz.org/ws/2"
CAA_BASE = "https://coverartarchive.org"
DEFAULT_USER_AGENT = "MusicTagger/3.0 (local script)"
DEFAULT_STOREFRONTS = ("kr", "us", "jp", "tw", "hk")

NOISE_PATTERNS = [
    r"\blyrics?\b",
    r"\b가사\b",
    r"\bofficial\b",
    r"\baudio\b",
    r"\bvideo\b",
    r"\bmusic\s*video\b",
    r"\bmv\b",
    r"\bperformance\b",
    r"\bteaser\b",
    r"\btopic\b",
    r"\blyric\s*video\b",
    r"\bfrom\s+the\s+album\b",
]

SEPARATOR_SPLIT_RE = re.compile(r"\s*(?:-|–|—|\||｜|/)\s*", re.UNICODE)
BRACKET_RE = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]", re.UNICODE)
WHITESPACE_RE = re.compile(r"\s+", re.UNICODE)
TRIM_PUNCT_RE = re.compile(r"^[\s\-–—_|·•:]+|[\s\-–—_|·•:]+$", re.UNICODE)
TRAILING_TAG_RE = re.compile(
    r"\s*(?:\(|\[)?\s*(?:official\s+audio|official\s+video|music\s*video|mv|lyrics?|lyric\s*video|audio|visualizer|performance|topic)\s*(?:\)|\])?\s*$",
    re.IGNORECASE,
)


@dataclass
class TrackInfo:
    title: str
    artist: str
    album: Optional[str] = None
    release_mbid: Optional[str] = None
    cover_art_url: Optional[str] = None
    cover_art_mime: Optional[str] = None
    lyrics: Optional[str] = None
    source: str = "unknown"


@dataclass
class SearchHit:
    title: str
    artist: str
    album: Optional[str] = None
    release_mbid: Optional[str] = None
    cover_art_url: Optional[str] = None
    cover_art_mime: Optional[str] = None
    provider: str = "unknown"
    kind: str = "track"
    raw: Optional[Dict[str, Any]] = None


class RateLimiter:
    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self._last = 0.0

    def wait(self) -> None:
        now = time.time()
        delta = now - self._last
        if delta < self.min_interval:
            time.sleep(self.min_interval - delta)
        self._last = time.time()


class MusicBrainzClient:
    def __init__(self, user_agent: str) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept": "application/json"})
        self.limiter = RateLimiter(1.1)

    def _search(self, endpoint: str, query: str, inc: str, limit: int = 10) -> List[Dict[str, Any]]:
        params = {"query": query, "fmt": "json", "limit": limit, "inc": inc}
        self.limiter.wait()
        r = self.session.get(f"{MB_BASE}/{endpoint}", params=params, timeout=25)
        r.raise_for_status()
        data = r.json()
        return data.get(f"{endpoint}s", [])

    def search_recordings(self, title: str, artist: Optional[str] = None) -> List[Dict[str, Any]]:
        query = build_mb_query("recording", title, artist)
        try:
            return self._search("recording", query, inc="releases+artist-credits+isrcs", limit=25)
        except Exception:
            return []

    def search_releases(self, album: str, artist: Optional[str] = None) -> List[Dict[str, Any]]:
        query = build_mb_query("release", album, artist)
        try:
            return self._search("release", query, inc="artist-credits", limit=25)
        except Exception:
            return []

    def cover_art_url(self, release_mbid: str) -> Optional[str]:
        if not release_mbid:
            return None
        return f"{CAA_BASE}/release/{release_mbid}/front-500"


class AppleSearchClient:
    def __init__(self, storefronts: Sequence[str]) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"})
        self.limiter = RateLimiter(0.25)
        cleaned = [s.strip().lower() for s in storefronts if s.strip()]
        self.storefronts = cleaned or list(DEFAULT_STOREFRONTS)

    def _search(self, term: str, entity: str, country: str, limit: int = 25) -> List[Dict[str, Any]]:
        params = {
            "term": term,
            "entity": entity,
            "limit": limit,
            "country": country,
            "media": "music",
        }
        self.limiter.wait()
        r = self.session.get("https://itunes.apple.com/search", params=params, timeout=25)
        r.raise_for_status()
        data = r.json()
        return data.get("results", []) if isinstance(data, dict) else []

    def _terms(self, title: str, artist: Optional[str]) -> List[str]:
        title = strip_noise(title)
        artist = strip_noise(artist or "") if artist else ""
        terms: List[str] = []

        title_variants = expand_title_variants(title)
        artist_variants = expand_artist_variants(artist) if artist else [""]

        if title and artist:
            for t in title_variants:
                for a in artist_variants:
                    terms.extend([f"{t} {a}", f"{a} {t}"])
            terms.extend(title_variants)
            terms.extend(artist_variants)
        elif title:
            terms.extend(title_variants)
        elif artist:
            terms.extend(artist_variants)

        return dedupe_preserve([normalize_space(t) for t in terms if normalize_space(t)])

    def search_track_hits(self, title: str, artist: Optional[str]) -> List[SearchHit]:
        hits: List[SearchHit] = []
        seen: set[Tuple[str, str, str, str]] = set()
        for country in self.storefronts:
            for term in self._terms(title, artist):
                try:
                    for item in self._search(term, entity="song", country=country):
                        track = normalize_space(str(item.get("trackName", "")))
                        art = normalize_space(str(item.get("artistName", "")))
                        album = _first_nonempty(item.get("collectionName"))
                        if not track or not art:
                            continue
                        key = (track.casefold(), art.casefold(), (album or "").casefold(), country)
                        if key in seen:
                            continue
                        seen.add(key)
                        cover = item.get("artworkUrl100") or item.get("artworkUrl60")
                        if cover:
                            cover = upscale_artwork_url(str(cover), 600)
                        hits.append(
                            make_hit(
                                track,
                                art,
                                album=album,
                                cover_art_url=cover,
                                provider=f"apple:{country}",
                                kind="track",
                                raw=item,
                            )
                        )
                except Exception:
                    continue
        return hits

    def search_album_hits(self, album: str, artist: Optional[str]) -> List[SearchHit]:
        hits: List[SearchHit] = []
        seen: set[Tuple[str, str, str]] = set()
        album_terms = self._terms(album, artist)
        for country in self.storefronts:
            for term in album_terms:
                try:
                    for item in self._search(term, entity="album", country=country):
                        collection = normalize_space(str(item.get("collectionName", "")))
                        art = normalize_space(str(item.get("artistName", "")))
                        if not collection or not art:
                            continue
                        key = (collection.casefold(), art.casefold(), country)
                        if key in seen:
                            continue
                        seen.add(key)
                        cover = item.get("artworkUrl100") or item.get("artworkUrl60")
                        if cover:
                            cover = upscale_artwork_url(str(cover), 600)
                        hits.append(
                            make_hit(
                                collection,
                                art,
                                cover_art_url=cover,
                                provider=f"apple:{country}",
                                kind="album",
                                raw=item,
                            )
                        )
                except Exception:
                    continue
        return hits


class DeezerClient:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"})
        self.limiter = RateLimiter(0.25)

    def _search(self, q: str) -> List[Dict[str, Any]]:
        params = {"q": q}
        self.limiter.wait()
        r = self.session.get("https://api.deezer.com/search", params=params, timeout=25)
        r.raise_for_status()
        data = r.json()
        return data.get("data", []) if isinstance(data, dict) else []

    def _terms(self, title: str, artist: Optional[str]) -> List[str]:
        title = strip_noise(title)
        artist = strip_noise(artist or "") if artist else ""
        terms: List[str] = []
        title_variants = expand_title_variants(title)
        artist_variants = expand_artist_variants(artist) if artist else [""]

        if title and artist:
            for t in title_variants:
                for a in artist_variants:
                    terms.extend([
                        f'artist:"{a}" track:"{t}"',
                        f'track:"{t}" artist:"{a}"',
                        f"{a} {t}",
                    ])
            terms.extend([title, artist])
        elif title:
            terms.extend([f'track:"{t}"' for t in title_variants])
            terms.extend(title_variants)
        elif artist:
            terms.append(artist)

        return dedupe_preserve([normalize_space(t) for t in terms if normalize_space(t)])

    def search_track_hits(self, title: str, artist: Optional[str]) -> List[SearchHit]:
        hits: List[SearchHit] = []
        seen: set[Tuple[str, str, str]] = set()
        for q in self._terms(title, artist):
            try:
                for item in self._search(q):
                    track = normalize_space(str(item.get("title", "")))
                    art = normalize_space(str((item.get("artist") or {}).get("name", "")))
                    album = normalize_space(str((item.get("album") or {}).get("title", ""))) or None
                    if not track or not art:
                        continue
                    key = (track.casefold(), art.casefold(), (album or "").casefold())
                    if key in seen:
                        continue
                    seen.add(key)
                    album_obj = item.get("album") or {}
                    cover = None
                    if isinstance(album_obj, dict):
                        cover = album_obj.get("cover_xl") or album_obj.get("cover_big") or album_obj.get("cover_medium")
                    hits.append(
                        make_hit(
                            track,
                            art,
                            album=album,
                            cover_art_url=cover,
                            provider="deezer",
                            kind="track",
                            raw=item,
                        )
                    )
            except Exception:
                continue
        return hits

    def search_album_hits(self, album: str, artist: Optional[str]) -> List[SearchHit]:
        hits: List[SearchHit] = []
        seen: set[Tuple[str, str]] = set()
        for q in self._terms(album, artist):
            try:
                for item in self._search(q):
                    album_name = normalize_space(str((item.get("album") or {}).get("title", ""))) or normalize_space(str(item.get("title", "")))
                    art = normalize_space(str((item.get("artist") or {}).get("name", "")))
                    if not album_name or not art:
                        continue
                    key = (album_name.casefold(), art.casefold())
                    if key in seen:
                        continue
                    seen.add(key)
                    album_obj = item.get("album") or {}
                    cover = None
                    if isinstance(album_obj, dict):
                        cover = album_obj.get("cover_xl") or album_obj.get("cover_big") or album_obj.get("cover_medium")
                    hits.append(
                        make_hit(
                            album_name,
                            art,
                            cover_art_url=cover,
                            provider="deezer",
                            kind="album",
                            raw=item,
                        )
                    )
            except Exception:
                continue
        return hits



class BugsClient:
    """Public Bugs pages for domestic metadata hints and cover art URLs.

    The client only reads public pages. It does not attempt to copy lyrics.
    """

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
        self.limiter = RateLimiter(0.4)

    def _get(self, url: str, params: Optional[Dict[str, Any]] = None) -> str:
        self.limiter.wait()
        r = self.session.get(url, params=params, timeout=25)
        r.raise_for_status()
        return r.text

    def _terms(self, title: str, artist: Optional[str]) -> List[str]:
        title = strip_noise(title)
        artist = strip_noise(artist or "") if artist else ""
        terms: List[str] = []
        title_variants = expand_title_variants(title)
        artist_variants = expand_artist_variants(artist) if artist else [""]

        if title and artist:
            for t in title_variants:
                for a in artist_variants:
                    terms.extend([f"{t} {a}", f"{a} {t}", t, a])
        elif title:
            terms.extend(title_variants)
        elif artist:
            terms.extend(artist_variants)

        return dedupe_preserve([normalize_space(t) for t in terms if normalize_space(t)])

    @staticmethod
    def _extract_ids(html: str, kind: str) -> List[str]:
        pattern = rf"https?://music\.bugs\.co\.kr/{kind}/(\d+)"
        ids = [m.group(1) for m in re.finditer(pattern, html, flags=re.IGNORECASE)]
        if ids:
            return dedupe_preserve(ids)
        # Fallback for relative links.
        pattern2 = rf"/{kind}/(\d+)"
        ids = [m.group(1) for m in re.finditer(pattern2, html, flags=re.IGNORECASE)]
        return dedupe_preserve(ids)

    @staticmethod
    def _strip_html(html: str) -> str:
        html = re.sub(r"<script.*?</script>", " ", html, flags=re.IGNORECASE | re.DOTALL)
        html = re.sub(r"<style.*?</style>", " ", html, flags=re.IGNORECASE | re.DOTALL)
        html = re.sub(r"<[^>]+>", " ", html)
        return normalize_space(unicodedata.normalize("NFKC", html))

    @staticmethod
    def _extract_title_from_html(html: str) -> Optional[str]:
        m = re.search(r"<title>\s*(.*?)\s*</title>", html, flags=re.IGNORECASE | re.DOTALL)
        if not m:
            return None
        title = re.sub(r"\s*-\s*벅스.*$", "", m.group(1)).strip()
        title = normalize_space(title)
        if "/" in title:
            left = normalize_space(title.split("/", 1)[0])
            if left:
                return left
        return title or None

    @staticmethod
    def _extract_artist_album_from_text(text: str) -> Tuple[Optional[str], Optional[str]]:
        artist = None
        album = None
        m = re.search(r"아티스트\s*\|\s*(.+?)\s*(?:앨범\s*\||재생 시간\s*\||$)", text, flags=re.IGNORECASE)
        if m:
            artist = normalize_space(m.group(1))
        m = re.search(r"앨범\s*\|\s*(.+?)\s*(?:재생 시간\s*\||고음질\s*\||$)", text, flags=re.IGNORECASE)
        if m:
            album = normalize_space(m.group(1))
        return artist or None, album or None

    @staticmethod
    def _extract_cover_url(html: str) -> Optional[str]:
        raw = html.replace('\\/', '/')
        patterns = [
            r"https://image\.bugsm\.co\.kr/album/images/[^\"'\s>]+",
            r"https?://image\.bugsm\.co\.kr/album/images/[^\"'\s>]+",
        ]
        for pat in patterns:
            m = re.search(pat, raw, flags=re.IGNORECASE)
            if m:
                return m.group(0)
        return None

    def _track_hit_from_page(self, track_id: str) -> Optional[SearchHit]:
        try:
            html = self._get(f"https://music.bugs.co.kr/track/{track_id}")
        except Exception:
            return None

        text = self._strip_html(html)
        title = self._extract_title_from_html(html)
        artist, album = self._extract_artist_album_from_text(text)
        cover = self._extract_cover_url(html)
        if not title:
            title = artist or f"track/{track_id}"
        if not artist:
            # Avoid empty artist names; keep whatever title prefix can be inferred.
            artist = ""

        # Use the page title fallback if it looks like "Title/Artist".
        if title and "/" in title and not artist:
            parts = [normalize_space(p) for p in title.split("/", 1)]
            if len(parts) == 2:
                title, artist = parts[0], parts[1]

        if not title or not artist:
            return None

        return make_hit(
            title=title,
            artist=artist,
            album=album,
            cover_art_url=cover,
            provider="bugs",
            kind="track",
            raw={"track_id": track_id},
        )

    def _album_hit_from_page(self, album_id: str) -> Optional[SearchHit]:
        try:
            html = self._get(f"https://music.bugs.co.kr/album/{album_id}")
        except Exception:
            return None

        text = self._strip_html(html)
        title = self._extract_title_from_html(html)
        artist = None
        album = title
        m = re.search(r"앨범 정보\s*아티스트\s*(.+?)\s*유형\s*", text, flags=re.IGNORECASE)
        if m:
            artist = normalize_space(m.group(1))
        if not artist:
            artist, _album = self._extract_artist_album_from_text(text)
        cover = self._extract_cover_url(html)
        if not title:
            return None
        if not artist:
            artist = ""
        if not artist:
            return None
        return make_hit(
            title=title,
            artist=artist,
            album=album,
            cover_art_url=cover,
            provider="bugs",
            kind="album",
            raw={"album_id": album_id},
        )

    def search_track_hits(self, title: str, artist: Optional[str]) -> List[SearchHit]:
        hits: List[SearchHit] = []
        seen: set[Tuple[str, str, str]] = set()
        for q in self._terms(title, artist):
            try:
                html = self._get("https://music.bugs.co.kr/search/track", params={"q": q})
            except Exception:
                continue
            for track_id in self._extract_ids(html, "track")[:8]:
                hit = self._track_hit_from_page(track_id)
                if not hit:
                    continue
                key = (hit.title.casefold(), hit.artist.casefold(), (hit.album or "").casefold())
                if key in seen:
                    continue
                seen.add(key)
                hits.append(hit)
        return hits

    def search_album_hits(self, album: str, artist: Optional[str]) -> List[SearchHit]:
        hits: List[SearchHit] = []
        seen: set[Tuple[str, str, str]] = set()
        for q in self._terms(album, artist):
            try:
                html = self._get("https://music.bugs.co.kr/search/album", params={"q": q})
            except Exception:
                continue
            for album_id in self._extract_ids(html, "album")[:8]:
                hit = self._album_hit_from_page(album_id)
                if not hit:
                    continue
                key = (hit.title.casefold(), hit.artist.casefold(), (hit.album or "").casefold())
                if key in seen:
                    continue
                seen.add(key)
                hits.append(hit)
        return hits

    def fetch_cover_art(self, title: str, artist: str, album: Optional[str] = None) -> Optional[str]:
        """Return only cover art that matches the chosen artist/title pair."""
        forced_artist = canonical_search_artist(artist)
        wanted_title = strip_noise(title)
        for hit in self.search_track_hits(title, artist):
            if forced_artist and not artist_matches(hit.artist, forced_artist):
                continue
            if wanted_title and title_score(hit.title, wanted_title) < 0.88:
                continue
            if hit.cover_art_url:
                return hit.cover_art_url
        if album:
            wanted_album = strip_noise(album)
            for hit in self.search_album_hits(album, artist):
                if forced_artist and not artist_matches(hit.artist, forced_artist):
                    continue
                if wanted_album and title_score(hit.title, wanted_album) < 0.88:
                    continue
                if hit.cover_art_url:
                    return hit.cover_art_url
        return None



class LyricsClient:
    def __init__(self, access_token: Optional[str]) -> None:
        self.access_token = access_token

    def fetch(self, title: str, artist: str) -> Optional[str]:
        if not self.access_token:
            return None
        try:
            import lyricsgenius  # type: ignore
        except Exception:
            return None

        try:
            genius = lyricsgenius.Genius(
                self.access_token,
                skip_non_songs=True,
                excluded_terms=["(Remix)", "(Live)", "(Instrumental)"],
            )
            song = genius.search_song(title, artist)
            if not song:
                return None
            lyrics = getattr(song, "lyrics", None)
            if not lyrics:
                return None
            return clean_lyrics_text(str(lyrics))
        except Exception:
            return None


# ----------------------------- helpers -----------------------------


class LRCLIBLyricsClient:
    """Fetch lyrics from LRCLIB public API, preferring plain lyrics."""
    def __init__(self, user_agent: str = DEFAULT_USER_AGENT):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent})

    def fetch(self, title: str, artist: str, album: Optional[str] = None) -> Optional[str]:
        params = {"track_name": title, "artist_name": search_artist_name(artist)}
        if album:
            params["album_name"] = album
        try:
            r = self.session.get("https://lrclib.net/api/search", params=params, timeout=25)
            r.raise_for_status()
            rows = r.json()
            if not isinstance(rows, list):
                return None
            best = None
            best_score = -1.0
            for row in rows:
                if not isinstance(row, dict) or row.get("instrumental"):
                    continue
                lyrics = row.get("plainLyrics")
                if not lyrics:
                    continue
                sc = 0.7 * score_text_match(str(row.get("trackName", "")), title)
                sc += 0.3 * score_text_match(str(row.get("artistName", "")), search_artist_name(artist))
                if sc > best_score:
                    best_score, best = sc, str(lyrics)
            return clean_lyrics_text(best) if best and best_score >= 0.55 else None
        except Exception:
            return None


def search_artist_name(artist: str) -> str:
    """Convert display artist like 'RESCENE (리센느)' to a compact search name."""
    return normalize_space(re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", artist or ""))


def canonical_search_artist(artist: Optional[str]) -> Optional[str]:
    """Return a compact artist string for matching/searching."""
    if not artist:
        return None
    value = normalize_space(search_artist_name(artist))
    return value or None


def artist_matches(candidate: str, expected: Optional[str]) -> bool:
    """Strict artist comparison used to block cross-artist bleed-through."""
    if not expected:
        return True
    cand = canonical_search_artist(candidate)
    exp = canonical_search_artist(expected)
    if not cand or not exp:
        return False
    return cand.casefold() == exp.casefold()


def title_score(candidate: str, expected: str) -> float:
    """Similarity on noise-stripped titles."""
    return score_text_match(strip_noise(candidate), strip_noise(expected))


def collect_title_candidates(
    path: Path,
    existing: Dict[str, str],
    title_override: Optional[str],
) -> List[str]:
    inferred_artist, inferred_title = split_filename(path)
    raw_candidates = [
        title_override,
        existing.get("title"),
        inferred_title,
        strip_noise(path.stem),
    ]
    out: List[str] = []
    for value in raw_candidates:
        if not value:
            continue
        cleaned = normalize_space(strip_noise(str(value)))
        if cleaned:
            out.append(cleaned)
    return dedupe_preserve(out)


def collect_search_artist_hints(
    path: Path,
    existing: Dict[str, str],
    artist_override: Optional[str],
    artist_display_override: Optional[str],
) -> List[str]:
    """Return artist hints in search priority order."""
    hints: List[str] = []

    explicit_inputs = [artist_override, artist_display_override]
    if any(explicit_inputs):
        for value in explicit_inputs:
            if not value:
                continue
            compact = canonical_search_artist(value)
            if compact:
                hints.append(compact)
        return dedupe_preserve(hints)

    inferred_artist, _ = split_filename(path)
    for value in [existing.get("artist"), inferred_artist]:
        if not value:
            continue
        compact = canonical_search_artist(value)
        if compact:
            hints.append(compact)

    return dedupe_preserve(hints)


def display_artist_from_filename(path: Path) -> Optional[str]:
    """Preserve bilingual artist spelling from filenames for the final tag."""
    stem = nfkc(path.stem)
    stem = re.sub(r"^\d+[\s._-]+", "", stem)
    parts = SEPARATOR_SPLIT_RE.split(stem, maxsplit=1)
    if len(parts) != 2:
        return None
    left = normalize_space(parts[0])
    left = re.sub(r"\s*\[(?:official|lyrics?|가사)[^]]*\]\s*$", "", left, flags=re.I)
    return left or None


def safe_filename_component(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*]', '_', text)
    text = re.sub(r"\s+", " ", text).strip().rstrip('.')
    return text or "Unknown"


def clean_lyrics_text(text: str) -> str:
    text = text.replace("\r\n", "\n").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def normalize_space(text: str) -> str:
    return WHITESPACE_RE.sub(" ", nfkc(text)).strip()


def dedupe_preserve(values: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for value in values:
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _first_nonempty(*values: Optional[str]) -> Optional[str]:
    for value in values:
        if value:
            value = normalize_space(str(value))
            if value:
                return value
    return None


def looks_like_noise(bracketed: str) -> bool:
    body = nfkc(bracketed).strip("()[]{} ")
    if not body:
        return True
    low = body.lower()
    return any(re.search(pat, low, flags=re.IGNORECASE) for pat in NOISE_PATTERNS)


def dominant_script_ratio(text: str) -> Tuple[float, float, float]:
    ascii_count = hangul_count = other_count = 0
    for ch in text:
        if ch.isascii() and ch.isalpha():
            ascii_count += 1
        elif "가" <= ch <= "힣":
            hangul_count += 1
        elif ch.isalpha():
            other_count += 1
    total = ascii_count + hangul_count + other_count
    if total == 0:
        return 0.0, 0.0, 0.0
    return ascii_count / total, hangul_count / total, other_count / total


def should_drop_alias(inner: str, outer: str) -> bool:
    inner = normalize_space(inner)
    outer = normalize_space(outer)
    if not inner:
        return True
    if looks_like_noise(inner):
        return True

    a_outer, h_outer, _o_outer = dominant_script_ratio(outer)
    a_inner, h_inner, _o_inner = dominant_script_ratio(inner)

    if a_outer >= 0.55 and h_inner >= 0.45:
        return True
    if h_outer >= 0.55 and a_inner >= 0.45:
        return True
    if (a_outer >= 0.55 and a_inner >= 0.55) or (h_outer >= 0.55 and h_inner >= 0.55):
        if len(inner) <= 12:
            return True
    return False


def strip_noise(text: str) -> str:
    text = nfkc(text)
    text = text.replace("_", " ").replace(".", " ")
    text = text.replace("[", "(").replace("]", ")")

    def repl(match: re.Match[str]) -> str:
        inner = match.group(0)
        return " " if looks_like_noise(inner) or should_drop_alias(inner, text) else inner

    text = BRACKET_RE.sub(repl, text)
    text = TRAILING_TAG_RE.sub(" ", text)
    for pat in NOISE_PATTERNS:
        text = re.sub(pat, " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\bfeaturing\b", "feat", text, flags=re.IGNORECASE)
    text = re.sub(r"\bft\.\b", "feat", text, flags=re.IGNORECASE)
    text = re.sub(r"\bfeat\.\b", "feat", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*\(\s*\)", " ", text)
    text = re.sub(r"\s*\[\s*\]", " ", text)
    text = TRIM_PUNCT_RE.sub("", text)
    return normalize_space(text)


def expand_title_variants(title: str) -> List[str]:
    title = strip_noise(title)
    variants = [title]
    # Drop a trailing parenthetical or dash suffix if strip_noise did not fully remove it.
    variants.append(normalize_space(re.sub(r"\s*[-–—]\s*[^-–—()\[\]{}]+$", "", title)))
    variants.append(normalize_space(TRAILING_TAG_RE.sub("", title)))
    variants.append(normalize_space(re.sub(r"\s+feat\b.*$", "", title, flags=re.IGNORECASE)))
    variants.append(normalize_space(re.sub(r"\s*\([^)]*\)$", "", title)))
    return dedupe_preserve([v for v in variants if v])


def expand_artist_variants(artist: str) -> List[str]:
    artist = strip_noise(artist)
    variants = [artist]
    variants.append(normalize_space(re.sub(r"\s*\([^)]*\)$", "", artist)))
    return dedupe_preserve([v for v in variants if v])


def upscale_artwork_url(url: str, size: int = 600) -> str:
    return re.sub(r"/\d+x\d+bb\.(?:jpg|jpeg|png)$", f"/{size}x{size}bb.jpg", url, flags=re.IGNORECASE)


def score_text_match(a: str, b: str) -> float:
    a_norm = normalize_space(a).casefold()
    b_norm = normalize_space(b).casefold()
    if not a_norm or not b_norm:
        return 0.0
    if a_norm == b_norm:
        return 1.0
    if a_norm in b_norm or b_norm in a_norm:
        return 0.92
    return difflib.SequenceMatcher(None, a_norm, b_norm).ratio()


def make_hit(
    title: str,
    artist: str,
    *,
    album: Optional[str] = None,
    release_mbid: Optional[str] = None,
    cover_art_url: Optional[str] = None,
    cover_art_mime: Optional[str] = None,
    provider: str = "unknown",
    kind: str = "track",
    raw: Optional[Dict[str, Any]] = None,
) -> SearchHit:
    return SearchHit(
        title=normalize_space(title),
        artist=normalize_space(artist),
        album=normalize_space(album) if album else None,
        release_mbid=release_mbid,
        cover_art_url=cover_art_url,
        cover_art_mime=cover_art_mime,
        provider=provider,
        kind=kind,
        raw=raw,
    )


def score_hit(hit: SearchHit, title: str, artist: Optional[str]) -> float:
    score = 0.0
    score += 0.78 * score_text_match(hit.title, title)
    if artist:
        score += 0.22 * score_text_match(hit.artist, artist)
    if hit.album:
        score += 0.02
    if hit.release_mbid:
        score += 0.02

    # Prefer source quality when scores are close.
    provider = hit.provider.lower()
    if provider.startswith("musicbrainz"):
        score += 0.04
    elif provider.startswith("apple"):
        score += 0.03
    elif provider.startswith("bugs"):
        score += 0.05
    elif provider.startswith("deezer"):
        score += 0.025
    return score


def build_mb_query(kind: str, title: str, artist: Optional[str] = None) -> str:
    title = normalize_space(title)
    artist = normalize_space(artist or "") if artist else ""
    parts: List[str] = []
    if kind == "recording":
        parts.append(f'recording:"{title}"')
        if artist:
            parts.append(f'artist:"{artist}"')
    else:
        parts.append(f'release:"{title}"')
        if artist:
            parts.append(f'artist:"{artist}"')
    return " AND ".join(parts)


def artist_from_credit(credit: Any) -> str:
    if isinstance(credit, dict):
        return str(credit.get("name", ""))
    return str(credit)


def extract_release_mbid(rec: Dict[str, Any]) -> Optional[str]:
    releases = rec.get("releases") or []
    if not releases:
        return None
    release = releases[0]
    if isinstance(release, dict):
        return release.get("id")
    return None


def score_recording(rec: Dict[str, Any], title: str, artist: Optional[str]) -> float:
    score = 0.0
    rec_title = str(rec.get("title", ""))
    score += 0.78 * score_text_match(rec_title, title)

    if artist:
        credits = rec.get("artist-credit") or []
        rec_artist = " ".join(artist_from_credit(c) for c in credits if artist_from_credit(c)).strip()
        score += 0.22 * score_text_match(rec_artist, artist)

    if rec.get("releases"):
        score += 0.02
    if rec.get("score") is not None:
        try:
            score += min(float(rec.get("score", 0)) / 100.0, 0.2)
        except Exception:
            pass
    return score


def best_recording_match(client: MusicBrainzClient, title: str, artist: Optional[str]) -> Optional[Dict[str, Any]]:
    attempts: List[Tuple[str, Optional[str]]] = []
    title = strip_noise(title)
    artist = strip_noise(artist or "") if artist else ""

    title_variants = expand_title_variants(title)
    artist_variants = expand_artist_variants(artist) if artist else [""]
    for t in title_variants:
        if artist:
            for a in artist_variants:
                attempts.append((t, a))
                attempts.append((t, None))
        else:
            attempts.append((t, None))

    seen_attempts: set[Tuple[str, str]] = set()
    attempts = [(t, a) for t, a in attempts if not ((t.casefold(), (a or "").casefold()) in seen_attempts or seen_attempts.add((t.casefold(), (a or "").casefold())))]

    best: Optional[Dict[str, Any]] = None
    best_score = -1.0

    for t, a in attempts:
        if not t:
            continue
        results = client.search_recordings(t, a or None)
        if not results:
            continue
        for rec in results:
            sc = score_recording(rec, t, a or artist or None)
            if sc > best_score:
                best_score = sc
                best = rec
        if best_score >= 0.96:
            break

    return best


def best_release_match(client: MusicBrainzClient, album: str, artist: Optional[str]) -> Optional[Dict[str, Any]]:
    album = strip_noise(album)
    artist = strip_noise(artist or "") if artist else ""
    attempts: List[Tuple[str, Optional[str]]] = []
    for alb in expand_title_variants(album):
        attempts.append((alb, artist or None))
        attempts.append((alb, None))

    seen_attempts: set[Tuple[str, str]] = set()
    attempts = [(a, b) for a, b in attempts if not ((a.casefold(), (b or "").casefold()) in seen_attempts or seen_attempts.add((a.casefold(), (b or "").casefold())))]

    best: Optional[Dict[str, Any]] = None
    best_score = -1.0

    for alb, art in attempts:
        if not alb:
            continue
        results = client.search_releases(alb, art)
        for rel in results:
            rel_title = str(rel.get("title", ""))
            rel_artist = ""
            credits = rel.get("artist-credit") or []
            if credits:
                rel_artist = " ".join(artist_from_credit(c) for c in credits if artist_from_credit(c)).strip()
            sc = 0.78 * score_text_match(rel_title, alb)
            if art:
                sc += 0.22 * score_text_match(rel_artist, art)
            if sc > best_score:
                best_score = sc
                best = rel
        if best_score >= 0.96:
            break

    return best


def mb_recording_to_hit(rec: Dict[str, Any]) -> SearchHit:
    artist_credit = rec.get("artist-credit") or []
    rec_artist = normalize_space(" ".join(artist_from_credit(c) for c in artist_credit if artist_from_credit(c)))
    release_mbid = extract_release_mbid(rec)
    album = None
    cover_url = None
    if release_mbid:
        release = rec.get("releases", [{}])[0]
        if isinstance(release, dict):
            album = normalize_space(str(release.get("title", ""))) or None
            cover_url = f"{CAA_BASE}/release/{release_mbid}/front-500"
    return make_hit(
        title=str(rec.get("title", "")),
        artist=rec_artist,
        album=album,
        release_mbid=release_mbid,
        cover_art_url=cover_url,
        provider="musicbrainz",
        kind="track",
        raw=rec,
    )


def mb_release_to_hit(rel: Dict[str, Any]) -> SearchHit:
    credits = rel.get("artist-credit") or []
    rel_artist = normalize_space(" ".join(artist_from_credit(c) for c in credits if artist_from_credit(c)))
    release_mbid = rel.get("id")
    return make_hit(
        title=str(rel.get("title", "")),
        artist=rel_artist,
        album=str(rel.get("title", "")),
        release_mbid=release_mbid,
        cover_art_url=f"{CAA_BASE}/release/{release_mbid}/front-500" if release_mbid else None,
        provider="musicbrainz",
        kind="album",
        raw=rel,
    )


def read_existing_tags(path: Path) -> Dict[str, str]:
    tags: Dict[str, str] = {}
    try:
        audio = ID3(path)
        for key, frame_id in [("title", "TIT2"), ("artist", "TPE1"), ("album", "TALB")]:
            frame = audio.get(frame_id)
            if frame and getattr(frame, "text", None):
                tags[key] = normalize_space(str(frame.text[0]))
    except ID3NoHeaderError:
        pass
    except Exception:
        pass
    return tags


def split_filename(path: Path) -> Tuple[Optional[str], Optional[str]]:
    stem = nfkc(path.stem)
    stem = re.sub(r"^\d+[\s._-]+", "", stem)
    stem = stem.replace("｜", "|")

    parts = SEPARATOR_SPLIT_RE.split(stem, maxsplit=1)
    if len(parts) == 2:
        left, right = parts
        return strip_noise(left), strip_noise(right)

    cleaned = strip_noise(stem)
    return None, cleaned or None


def build_candidate_pairs(
    path: Path,
    existing: Dict[str, str],
    artist_override: Optional[str],
    title_override: Optional[str],
) -> List[Tuple[str, str]]:
    inferred_artist, inferred_title = split_filename(path)

    # Preserve the user's explicit search artist as a hard constraint.
    if artist_override:
        artist_candidates: List[Optional[str]] = [artist_override]
    else:
        artist_candidates = [existing.get("artist"), inferred_artist, None]

    # Preserve the user's explicit title as a hard constraint.
    if title_override:
        title_candidates: List[Optional[str]] = [title_override]
    else:
        title_candidates = [existing.get("title"), inferred_title, strip_noise(path.stem)]

    # Keep the original best guesses, but only as fallback search pairs.
    fallback_pairs: List[Tuple[Optional[str], Optional[str]]] = []
    if not artist_override and not title_override:
        fallback_pairs = [
            (existing.get("artist"), existing.get("title")),
            (existing.get("artist"), inferred_title),
            (inferred_artist, existing.get("title")),
            (None, inferred_title),
            (None, existing.get("title")),
        ]

    candidates: List[Tuple[Optional[str], Optional[str]]] = []
    for artist in artist_candidates:
        for title in title_candidates:
            candidates.append((artist, title))
    candidates.extend(fallback_pairs)

    seen: set[Tuple[str, str]] = set()
    out: List[Tuple[str, str]] = []
    for artist, title in candidates:
        a = normalize_space(artist or "") if artist else ""
        t = normalize_space(title or "") if title else ""
        if not t:
            continue
        key = (a.casefold(), t.casefold())
        if key in seen:
            continue
        seen.add(key)
        out.append((a, t))
    return out


def choose_track_info(
    path: Path,
    mb: MusicBrainzClient,
    apple: AppleSearchClient,
    deezer: DeezerClient,
    bugs: BugsClient,
    artist_override: Optional[str],
    title_override: Optional[str],
    artist_display_override: Optional[str] = None,
) -> TrackInfo:
    existing = read_existing_tags(path)

    title_candidates = collect_title_candidates(path, existing, title_override)
    search_artist_hints = collect_search_artist_hints(path, existing, artist_override, artist_display_override)

    def _provider_search_track(provider: str, title_q: str, artist_q: Optional[str]) -> List[SearchHit]:
        if provider == "musicbrainz":
            return [mb_recording_to_hit(rec) for rec in mb.search_recordings(title_q, artist_q)]
        if provider == "apple":
            return apple.search_track_hits(title_q, artist_q)
        if provider == "deezer":
            return deezer.search_track_hits(title_q, artist_q)
        if provider == "bugs":
            return bugs.search_track_hits(title_q, artist_q)
        return []

    def _provider_search_album(provider: str, album_q: str, artist_q: Optional[str]) -> List[SearchHit]:
        if provider == "musicbrainz":
            return [mb_release_to_hit(rel) for rel in mb.search_releases(album_q, artist_q)]
        if provider == "apple":
            return apple.search_album_hits(album_q, artist_q)
        if provider == "deezer":
            return deezer.search_album_hits(album_q, artist_q)
        if provider == "bugs":
            return bugs.search_album_hits(album_q, artist_q)
        return []

    def _log_reject(kind: str, provider: str, hit: SearchHit, reason: str, query_title: str, query_artist: Optional[str]) -> None:
        artist_hint = query_artist or "-"
        print(
            f"[{path.name}] reject {provider}/{kind}: {reason} "
            f"(query title='{query_title}', query artist='{artist_hint}', got '{hit.artist} - {hit.title}')"
        )

    print(f"[{path.name}] STEP 1/5 메타데이터 검색")
    best_track: Optional[SearchHit] = None
    best_track_score = -1.0
    best_track_query_title = ""

    for title_q in title_candidates:
        if not title_q:
            continue
        for artist_q in (search_artist_hints or [None]):
            for provider in ("musicbrainz", "bugs", "apple", "deezer"):
                try:
                    hits = _provider_search_track(provider, title_q, artist_q)
                except Exception as exc:
                    print(f"[{path.name}] reject {provider}/track: search error ({exc})")
                    continue
                for hit in hits:
                    if artist_q and not artist_matches(hit.artist, artist_q):
                        _log_reject("track", provider, hit, f"artist mismatch (forced '{artist_q}')", title_q, artist_q)
                        continue
                    if title_score(hit.title, title_q) < 0.88:
                        _log_reject("track", provider, hit, "title mismatch", title_q, artist_q)
                        continue
                    sc = score_hit(hit, title_q, artist_q)
                    if sc > best_track_score:
                        best_track = hit
                        best_track_score = sc
                        best_track_query_title = title_q

    print(f"[{path.name}] STEP 2/5 커버/앨범 검색")
    best_album: Optional[SearchHit] = None
    best_album_score = -1.0
    album_candidates: List[str] = []
    for candidate in [existing.get("album"), best_track.album if best_track else None]:
        if candidate:
            cleaned = normalize_space(strip_noise(candidate))
            if cleaned:
                album_candidates.append(cleaned)
    album_candidates = dedupe_preserve(album_candidates)

    album_artist_hint = best_track.artist if best_track else (search_artist_hints[0] if search_artist_hints else None)
    if album_candidates:
        for album_q in album_candidates:
            for artist_q in ([album_artist_hint] if album_artist_hint else [None]):
                for provider in ("musicbrainz", "bugs", "apple", "deezer"):
                    try:
                        hits = _provider_search_album(provider, album_q, artist_q)
                    except Exception as exc:
                        print(f"[{path.name}] reject {provider}/album: search error ({exc})")
                        continue
                    for hit in hits:
                        if artist_q and not artist_matches(hit.artist, artist_q):
                            _log_reject("album", provider, hit, f"artist mismatch (forced '{artist_q}')", album_q, artist_q)
                            continue
                        if title_score(hit.title, album_q) < 0.88:
                            _log_reject("album", provider, hit, "album title mismatch", album_q, artist_q)
                            continue
                        sc = score_hit(hit, album_q, artist_q)
                        if sc > best_album_score:
                            best_album = hit
                            best_album_score = sc

    if best_track:
        title = normalize_space(strip_noise(best_track.title)) or best_track_query_title or best_track.title
        artist = normalize_space(best_track.artist)
        album = best_track.album or (best_album.album if best_album else None)
        release_mbid = best_track.release_mbid or (best_album.release_mbid if best_album else None)
        cover_art_url = best_track.cover_art_url or (best_album.cover_art_url if best_album else None)
        cover_art_mime = best_track.cover_art_mime or (best_album.cover_art_mime if best_album else None)
        source = f"{best_track.provider}:{best_track.kind}"
    else:
        title = title_candidates[0] if title_candidates else (existing.get("title") or path.stem)
        artist = search_artist_hints[0] if search_artist_hints else (existing.get("artist") or "")
        album = best_album.album if best_album else existing.get("album")
        release_mbid = best_album.release_mbid if best_album else None
        cover_art_url = best_album.cover_art_url if best_album else None
        cover_art_mime = best_album.cover_art_mime if best_album else None
        source = "local"

    return TrackInfo(
        title=normalize_space(title),
        artist=normalize_space(artist),
        album=normalize_space(album) if album else None,
        release_mbid=release_mbid,
        cover_art_url=cover_art_url,
        cover_art_mime=cover_art_mime,
        source=source,
    )


def fetch_cover_art_bytes(url: str) -> Tuple[Optional[bytes], Optional[str]]:
    try:
        r = requests.get(url, timeout=30)
        r.raise_for_status()
        content_type = r.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if not content_type.startswith("image/"):
            return None, None
        return r.content, content_type
    except Exception:
        return None, None


def ensure_id3(path: Path) -> ID3:
    try:
        return ID3(path)
    except ID3NoHeaderError:
        return ID3()


def update_mp3(path: Path, info: TrackInfo, dry_run: bool = False) -> Dict[str, bool]:
    changed: Dict[str, bool] = {"title": False, "artist": False, "album": False, "lyrics": False, "art": False}

    audio = ensure_id3(path)

    def set_text(frame_id: str, frame_cls: Any, value: Optional[str], change_key: str) -> None:
        if not value:
            return
        current = audio.get(frame_id)
        existing = None
        if current and getattr(current, "text", None):
            existing = normalize_space(str(current.text[0]))
        if existing != value:
            audio[frame_id] = frame_cls(encoding=3, text=value)
            changed[change_key] = True

    set_text("TIT2", TIT2, info.title, "title")
    set_text("TPE1", TPE1, info.artist, "artist")

    if info.album:
        set_text("TALB", TALB, info.album, "album")
        if not audio.get("TPE2") or not getattr(audio.get("TPE2"), "text", None):
            audio["TPE2"] = TPE2(encoding=3, text=info.artist)

    if info.lyrics:
        existing_lyrics = audio.getall("USLT")
        same = any(getattr(x, "text", None) and normalize_space(str(x.text)) == normalize_space(info.lyrics) for x in existing_lyrics)
        if not same:
            audio.setall("USLT", [USLT(encoding=3, lang="eng", desc="Lyrics", text=info.lyrics)])
            changed["lyrics"] = True

    if info.cover_art_url:
        art, mime = fetch_cover_art_bytes(info.cover_art_url)
        if art:
            audio.delall("APIC")
            audio.add(APIC(encoding=3, mime=mime or info.cover_art_mime or "image/jpeg", type=3, desc="Cover", data=art))
            changed["art"] = True

    if not dry_run:
        audio.save(path)

    return changed


def process_file(
    path: Path,
    mb: MusicBrainzClient,
    apple: AppleSearchClient,
    deezer: DeezerClient,
    bugs: BugsClient,
    lyrics_client: LyricsClient,
    lrclib_client: LRCLIBLyricsClient,
    artist_override: Optional[str],
    title_override: Optional[str],
    artist_display_override: Optional[str] = None,
    rename_file: bool = True,
    dry_run: bool = False,
    progress_callback: Optional[Any] = None,
) -> None:
    def emit(stage: str, detail: str) -> None:
        if progress_callback:
            try:
                progress_callback(stage, detail)
            except Exception:
                pass

    print(f"[{path.name}] STEP 1/5 메타데이터 검색")
    emit("메타데이터 검색", "후보 비교 중")
    info = choose_track_info(path, mb, apple, deezer, bugs, artist_override, title_override, artist_display_override=artist_display_override)

    if artist_display_override:
        info.artist = normalize_space(artist_display_override)
    else:
        file_display_artist = display_artist_from_filename(path)
        if file_display_artist and artist_matches(file_display_artist, info.artist):
            info.artist = file_display_artist

    if info.release_mbid and not info.cover_art_url:
        info.cover_art_url = mb.cover_art_url(info.release_mbid)

    print(f"[{path.name}] STEP 2/5 커버 검색")
    emit("커버 검색", "앨범아트 확인 중")
    bugs_cover = bugs.fetch_cover_art(info.title, info.artist, info.album)
    if bugs_cover:
        info.cover_art_url = bugs_cover

    print(f"[{path.name}] STEP 3/5 가사 검색")
    emit("가사 검색", "가사 조회 중")
    info.lyrics = lrclib_client.fetch(info.title, info.artist, info.album)
    if not info.lyrics:
        info.lyrics = lyrics_client.fetch(info.title, search_artist_name(info.artist))
    print(f"[{path.name}] lyrics: {'yes' if info.lyrics else 'no'}")

    print(f"[{path.name}] STEP 4/5 태그 저장")
    emit("태그 저장", "ID3 태그 기록 중")
    changed = update_mp3(path, info, dry_run=dry_run)
    status = "DRY-RUN" if dry_run else "UPDATED"
    print(f"[{status}] {path.name}")
    print(f"  source: {info.source}")
    print(f"  title : {info.title}")
    print(f"  artist: {info.artist}")
    if info.album:
        print(f"  album : {info.album}")
    if info.cover_art_url:
        print("  art   : yes")
    if any(changed.values()):
        print(f"  fields: {', '.join(k for k, v in changed.items() if v)}")
    else:
        print("  fields: none")

    if rename_file:
        print(f"[{path.name}] STEP 5/5 파일명 변경")
        emit("파일명 변경", "파일명 정리 중")
        target_name = f"{safe_filename_component(info.artist)} - {safe_filename_component(info.title)}{path.suffix.lower()}"
        target = path.with_name(target_name)
        if target != path:
            print(f"  rename: {target.name}")
            if not dry_run:
                if target.exists():
                    raise FileExistsError(f"Rename target already exists: {target}")
                path.rename(target)

    emit("완료", "처리 완료")
    print(f"[{path.name}] 완료")


def iter_mp3_files(root: Path, recursive: bool) -> Iterable[Path]:
    if root.is_file():
        if root.suffix.lower() == ".mp3":
            yield root
        return

    pattern = "**/*.mp3" if recursive else "*.mp3"
    for p in sorted(root.glob(pattern)):
        if p.is_file() and p.suffix.lower() == ".mp3":
            yield p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Auto-tag MP3 files with metadata, lyrics, and album art.")
    parser.add_argument("--path", required=True, help="MP3 file or folder to process")
    parser.add_argument("--recursive", action="store_true", help="Scan folders recursively")
    parser.add_argument("--dry-run", action="store_true", help="Show changes without writing tags")
    parser.add_argument("--artist", default=None, help="Override artist for all files")
    parser.add_argument("--title", default=None, help="Override title for a single file")
    parser.add_argument("--artist-display", default=None, help="Final artist spelling to store, e.g. RESCENE (리센느)")
    parser.add_argument("--no-rename", action="store_true", help="Do not rename the MP3 to Artist - Title.mp3")
    parser.add_argument("--user-agent", default=os.getenv("MUSICBRAINZ_USER_AGENT", DEFAULT_USER_AGENT), help="MusicBrainz User-Agent header")
    parser.add_argument(
        "--storefronts",
        default=os.getenv("ITUNES_STOREFRONTS", ",".join(DEFAULT_STOREFRONTS)),
        help="Comma-separated Apple storefronts to query (default: kr,us,jp,tw,hk)",
    )
    args = parser.parse_args(argv)

    root = Path(args.path).expanduser().resolve()
    if not root.exists():
        print(f"Path not found: {root}", file=sys.stderr)
        return 2

    storefronts = [s.strip() for s in str(args.storefronts).split(",") if s.strip()]
    mb = MusicBrainzClient(user_agent=args.user_agent)
    apple = AppleSearchClient(storefronts=storefronts)
    deezer = DeezerClient()
    lyrics_client = LyricsClient(access_token=os.getenv("GENIUS_ACCESS_TOKEN"))
    lrclib_client = LRCLIBLyricsClient(user_agent=args.user_agent)
    bugs = BugsClient()

    files = list(iter_mp3_files(root, args.recursive))
    if not files:
        print("No MP3 files found.")
        return 0

    for path in files:
        try:
            process_file(path, mb, apple, deezer, bugs, lyrics_client, lrclib_client, args.artist, args.title, artist_display_override=args.artist_display, rename_file=not args.no_rename, dry_run=args.dry_run)
        except requests.HTTPError as e:
            print(f"[ERROR] {path.name}: HTTP error: {e}", file=sys.stderr)
        except requests.RequestException as e:
            print(f"[ERROR] {path.name}: network error: {e}", file=sys.stderr)
        except Exception as e:
            print(f"[ERROR] {path.name}: {e}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
