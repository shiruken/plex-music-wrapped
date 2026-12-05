#!/usr/bin/env python3
"""
plex_music_wrapped.py - Spotify Wrapped style static HTML recap for Plex/Plexamp,
built directly from Plex's native play history (so offline Plexamp plays are included!).

Adapted from rugged96/plex-wrapped (MIT License) with:
  - Direct Plex native history & library metadata fetching with local JSON caching
  - Embedded compressed album/artist artwork via Plex's photo transcoder
  - Music-deep cards: Top Albums, Genres & Release Decades, Biggest Day & Streak,
    Full 24-hour listening chart, and All-Time Hall of Fame
  - Dedicated two-user "Together" deck: compatibility score, shared artists/tracks,
    "who listened first" timelines, signature divergences, and all-time overlap

Zero external dependencies (Python 3.8+ standard library only).

Usage:
  cp .env.example .env   # set PLEX_URL and PLEX_TOKEN
  python3 plex_music_wrapped.py --year 2026
  python3 plex_music_wrapped.py --year 2026 --users "1=Alice,2=Bob"
  python3 plex_music_wrapped.py --year 2026 --refresh
"""

import argparse
import base64
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

DEFAULT_FALLBACK_SECS = 210  # fallback duration if a deleted track isn't in library metadata

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MON = ["J", "F", "M", "A", "M", "J", "J", "A", "S", "O", "N", "D"]
MONTHS = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def load_dotenv(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def make_ssl_context(insecure: bool):
    if not insecure:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def e(s):
    return html.escape(str(s if s is not None else ""))


def local_dt(ts, tz_name=None):
    t = dt.datetime.fromtimestamp(int(ts), dt.timezone.utc)
    if tz_name:
        try:
            from zoneinfo import ZoneInfo

            return t.astimezone(ZoneInfo(tz_name))
        except Exception:
            pass
    return t.astimezone()


def hrs(s):
    h = s / 3600
    return f"{h:,.0f}" if h >= 10 else f"{h:.1f}"


def plural(n, w):
    return f"{n:,} {w}{'' if n == 1 else 's'}"


def hour_label(h):
    return {0: "midnight", 12: "noon"}.get(h, f"{h % 12} {'AM' if h < 12 else 'PM'}")


def fmt_date(d):
    return f"{MONTHS[d.month - 1]} {d.day}"


def fmt_date_short(d):
    return f"{MONTHS[d.month - 1][:3]} {d.day}"


def slug(s):
    return re.sub(r"[^\w.-]+", "_", s.strip().lower()).strip("_") or "user"


# ---------- Plex API client & cache ----------
def http_json(url, headers=None, timeout=120, ssl_ctx=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


class PlexClient:
    def __init__(self, base_url: str, token: str, insecure: bool = False):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.ssl_ctx = make_ssl_context(insecure)

    def get(self, path: str, params=None):
        query = dict(params or {})
        query["X-Plex-Token"] = self.token
        qs = urllib.parse.urlencode(query)
        url = f"{self.base_url}{path}?{qs}"
        return http_json(url, headers={"Accept": "application/json"}, ssl_ctx=self.ssl_ctx)

    def get_accounts(self):
        data = self.get("/accounts")
        accounts = data.get("MediaContainer", {}).get("Account", [])
        return {str(a["id"]): a.get("name") or f"Account {a['id']}" for a in accounts}

    def get_music_sections(self):
        data = self.get("/library/sections")
        dirs = data.get("MediaContainer", {}).get("Directory", [])
        return [
            {"id": str(d["key"]), "title": d.get("title", "Music")}
            for d in dirs
            if d.get("type") == "artist"
        ]

    def get_history_for_section(self, section_id: str, page_size: int = 1000):
        items = []
        start = 0
        while True:
            data = self.get(
                "/status/sessions/history/all",
                {
                    "sort": "viewedAt:desc",
                    "librarySectionID": section_id,
                    "X-Plex-Container-Start": start,
                    "X-Plex-Container-Size": page_size,
                },
            )
            mc = data.get("MediaContainer", {})
            batch = mc.get("Metadata", [])
            if not batch:
                break
            items.extend(batch)
            total = mc.get("totalSize")
            start += len(batch)
            if (total is not None and start >= int(total)) or len(batch) < page_size:
                break
        return items

    def get_section_tracks(self, section_id: str, page_size: int = 2000):
        tracks = {}
        start = 0
        while True:
            data = self.get(
                f"/library/sections/{section_id}/all",
                {
                    "type": 10,  # track
                    "X-Plex-Container-Start": start,
                    "X-Plex-Container-Size": page_size,
                },
            )
            mc = data.get("MediaContainer", {})
            batch = mc.get("Metadata", [])
            if not batch:
                break
            for t in batch:
                rk = str(t.get("ratingKey", ""))
                if not rk:
                    continue
                tracks[rk] = {
                    "ratingKey": rk,
                    "title": t.get("title"),
                    "parentTitle": t.get("parentTitle"),
                    "grandparentTitle": t.get("grandparentTitle"),
                    "originalTitle": t.get("originalTitle"),
                    "duration": t.get("duration"),
                    "parentYear": t.get("parentYear") or t.get("year"),
                    "thumb": t.get("thumb") or t.get("parentThumb"),
                    "grandparentThumb": t.get("grandparentThumb"),
                    "parentRatingKey": str(t.get("parentRatingKey", "")),
                    "grandparentRatingKey": str(t.get("grandparentRatingKey", "")),
                    "userRating": t.get("userRating"),
                }
            total = mc.get("totalSize")
            start += len(batch)
            if (total is not None and start >= int(total)) or len(batch) < page_size:
                break
        return tracks

    def get_section_artists(self, section_id: str):
        data = self.get(f"/library/sections/{section_id}/all", {"type": 8})
        artists = {}
        for a in data.get("MediaContainer", {}).get("Metadata", []):
            rk = str(a.get("ratingKey", ""))
            if not rk:
                continue
            artists[rk] = {
                "title": a.get("title"),
                "thumb": a.get("thumb"),
                "genres": [g["tag"] for g in a.get("Genre", []) if "tag" in g],
                "styles": [s["tag"] for s in a.get("Style", []) if "tag" in s],
                "moods": [m["tag"] for m in a.get("Mood", []) if "tag" in m],
            }
        return artists


def fetch_plex_cache(plex_url: str, plex_token: str, cache_path: str, insecure: bool = False):
    plex = PlexClient(plex_url, plex_token, insecure=insecure)
    print(f"Connecting to Plex at {plex_url} ...")
    try:
        accounts = plex.get_accounts()
        music_sections = plex.get_music_sections()
    except urllib.error.URLError as exc:
        print(f"ERROR: Could not reach Plex server: {exc}", file=sys.stderr)
        sys.exit(1)

    if not music_sections:
        print("ERROR: No music libraries found on this Plex server.", file=sys.stderr)
        sys.exit(1)

    all_history = []
    all_tracks = {}
    all_artists = {}

    for sec in music_sections:
        sid = sec["id"]
        print(f"Fetching play history for '{sec['title']}' (section {sid}) ...")
        hist = plex.get_history_for_section(sid)
        track_hist = [h for h in hist if h.get("type") == "track" or h.get("grandparentTitle")]
        all_history.extend(track_hist)
        print(f"  Retrieved {len(track_hist):,} plays")

        print(f"Fetching track & artist metadata for '{sec['title']}' ...")
        sec_tracks = plex.get_section_tracks(sid)
        sec_artists = plex.get_section_artists(sid)
        all_tracks.update(sec_tracks)
        all_artists.update(sec_artists)
        print(f"  Indexed {len(sec_tracks):,} tracks and {len(sec_artists):,} artists")

    cache = {
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "plex_url": plex_url,
        "accounts": accounts,
        "music_sections": music_sections,
        "history": all_history,
        "tracks": all_tracks,
        "artists": all_artists,
    }
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    size_mb = os.path.getsize(cache_path) / (1024 * 1024)
    print(f"Saved cache to {cache_path} ({size_mb:.2f} MB)\n")
    return cache


def print_inspect_summary(cache, by_account, year):
    accounts = {str(k): v for k, v in cache.get("accounts", {}).items()}
    print(f"Plex accounts ({len(accounts)}):")
    for aid, name in sorted(accounts.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 999999999):
        plays = by_account.get(aid, [])
        if not plays and aid == "0":
            continue
        by_yr = Counter(p["year"] for p in plays)
        yr_str = ", ".join(f"{y}: {c:,}" for y, c in sorted(by_yr.items())) or "no plays"
        print(f"  [{aid}] {name} — {len(plays):,} total plays ({yr_str})")
        cur = [p for p in plays if p["year"] == year]
        if cur:
            mins = sum(p["secs"] for p in cur) // 60
            top3 = ", ".join(f"{a} ({c})" for a, c in Counter(p["artist"] for p in cur).most_common(3))
            print(f"       {year}: {len(cur):,} plays · {mins:,} min · Top: {top3}")


# ---------- artwork fetcher & cache ----------
class ArtworkFetcher:
    def __init__(self, plex_url, plex_token, cache_dir="data/art_cache", insecure=False, enabled=True):
        self.plex_url = (plex_url or "").rstrip("/")
        self.plex_token = plex_token or ""
        self.cache_dir = cache_dir
        self.ssl_ctx = make_ssl_context(insecure)
        self.enabled = enabled and bool(self.plex_url and self.plex_token)
        self._mem = {}
        self.fetched = 0
        self.cached = 0
        self.failed = 0
        if self.enabled:
            os.makedirs(self.cache_dir, exist_ok=True)

    def get_data_uri(self, thumb_path: str, size: int = 240) -> str:
        if not self.enabled or not thumb_path:
            return ""
        key = f"{thumb_path}@{size}"
        if key in self._mem:
            return self._mem[key]

        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        disk_path = os.path.join(self.cache_dir, f"{h}.jpg")

        raw = None
        if os.path.exists(disk_path) and os.path.getsize(disk_path) > 0:
            with open(disk_path, "rb") as f:
                raw = f.read()
            self.cached += 1
        else:
            qs = urllib.parse.urlencode(
                {
                    "url": thumb_path,
                    "width": size,
                    "height": size,
                    "minSize": 1,
                    "upscale": 1,
                    "format": "jpg",
                    "X-Plex-Token": self.plex_token,
                }
            )
            url = f"{self.plex_url}/photo/:/transcode?{qs}"
            try:
                req = urllib.request.Request(url)
                with urllib.request.urlopen(req, timeout=20, context=self.ssl_ctx) as resp:
                    raw = resp.read()
                if raw:
                    with open(disk_path, "wb") as f:
                        f.write(raw)
                    self.fetched += 1
                else:
                    self.failed += 1
            except Exception:
                raw = None
                self.failed += 1

        uri = f"data:image/jpeg;base64,{base64.b64encode(raw).decode('ascii')}" if raw else ""
        self._mem[key] = uri
        return uri


# ---------- data enrichment ----------
def parse_user_map(users_arg, accounts):
    """
    Parse --users like '1=Alice,2=Bob' or 'alice_plex=Alice,bob_plex=Bob'.
    Returns ordered list of (account_id_str, display_name).
    """
    acct_by_id = {str(k): v for k, v in accounts.items()}
    acct_by_name = {v.lower(): str(k) for k, v in accounts.items()}

    if not users_arg:
        return [(aid, name) for aid, name in sorted(acct_by_id.items()) if aid != "0"]

    result = []
    for part in users_arg.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            ident, label = part.split("=", 1)
            ident, label = ident.strip(), label.strip()
        else:
            ident, label = part, None

        if ident in acct_by_id:
            aid = ident
            name = label or acct_by_id[aid]
        elif ident.lower() in acct_by_name:
            aid = acct_by_name[ident.lower()]
            name = label or acct_by_id[aid]
        else:
            print(f"WARNING: User '{ident}' not found in Plex accounts; skipping.", file=sys.stderr)
            continue
        result.append((aid, name))
    return result


def enrich_history(history, tracks, artists, tz_name, exclude_artists, night_cutoff):
    """Convert raw Plex history items into enriched play records grouped by accountID."""
    exclude = {a.strip().lower() for a in exclude_artists if a.strip()}
    by_account = defaultdict(list)

    for h in history:
        va = h.get("viewedAt")
        if va is None:
            continue
        aid = str(h.get("accountID", ""))
        rk = str(h.get("ratingKey", ""))
        tmeta = tracks.get(rk, {})

        artist = (
            tmeta.get("originalTitle")
            or h.get("originalTitle")
            or h.get("grandparentTitle")
            or tmeta.get("grandparentTitle")
            or "Unknown Artist"
        )
        album_artist = h.get("grandparentTitle") or tmeta.get("grandparentTitle") or artist
        if artist.lower() in exclude or album_artist.lower() in exclude:
            continue

        t = local_dt(va, tz_name)
        if night_cutoff is not None and (t.hour >= night_cutoff or t.hour < 5):
            continue

        dur_ms = tmeta.get("duration") or h.get("duration")
        dur_secs = int(round(int(dur_ms) / 1000)) if dur_ms else DEFAULT_FALLBACK_SECS

        ark = tmeta.get("grandparentRatingKey") or ""
        ameta = artists.get(ark, {})

        album = h.get("parentTitle") or tmeta.get("parentTitle") or "Unknown Album"
        title = h.get("title") or tmeta.get("title") or "Unknown Track"
        album_thumb = h.get("parentThumb") or tmeta.get("thumb") or h.get("thumb") or ""
        artist_thumb = ameta.get("thumb") or h.get("grandparentThumb") or tmeta.get("grandparentThumb") or album_thumb

        by_account[aid].append(
            {
                "t": t,
                "ts": int(va),
                "year": t.year,
                "secs": dur_secs,
                "artist": artist,
                "album_artist": album_artist,
                "album": album,
                "title": title,
                "release_year": int(tmeta["parentYear"]) if tmeta.get("parentYear") else None,
                "genres": ameta.get("genres", []),
                "moods": ameta.get("moods", []),
                "album_thumb": album_thumb,
                "artist_thumb": artist_thumb,
            }
        )
    return by_account


def longest_streak(dates):
    if not dates:
        return 0, None, None
    ds = sorted(set(dates))
    best = (1, ds[0], ds[0])
    cur_len, cur_start = 1, ds[0]
    for i in range(1, len(ds)):
        if (ds[i] - ds[i - 1]).days == 1:
            cur_len += 1
        else:
            if cur_len > best[0]:
                best = (cur_len, cur_start, ds[i - 1])
            cur_len, cur_start = 1, ds[i]
    if cur_len > best[0]:
        best = (cur_len, cur_start, ds[-1])
    return best


# ---------- individual stats ----------
def compute_user_stats(all_plays, year):
    by_year_secs = Counter()
    by_year_plays = Counter()
    for p in all_plays:
        by_year_secs[p["year"]] += p["secs"]
        by_year_plays[p["year"]] += 1

    cur = [p for p in all_plays if p["year"] == year]
    if not cur:
        return None

    art_plays = Counter()
    art_secs = Counter()
    alb_plays = Counter()
    trk_plays = Counter()
    genres = Counter()
    decades = Counter()
    rel_years = []

    art_thumb = {}
    art_fallback = {}
    alb_thumb = {}
    trk_thumb = {}

    months = [0] * 12
    hours = [0] * 24
    wdays = Counter()
    day_plays = Counter()
    day_secs = Counter()
    day_artists = defaultdict(Counter)
    month_artists = [Counter() for _ in range(12)]
    first_play_in_year = {}

    for p in cur:
        a = p["artist"]
        alb = (p["album"], a)
        trk = (p["title"], a)

        art_plays[a] += 1
        art_secs[a] += p["secs"]
        alb_plays[alb] += 1
        trk_plays[trk] += 1

        if a not in art_thumb and p["artist_thumb"]:
            art_thumb[a] = p["artist_thumb"]
        if a not in art_fallback and p["album_thumb"]:
            art_fallback[a] = p["album_thumb"]
        if alb not in alb_thumb and p["album_thumb"]:
            alb_thumb[alb] = p["album_thumb"]
        if trk not in trk_thumb and p["album_thumb"]:
            trk_thumb[trk] = p["album_thumb"]

        for g in p["genres"]:
            genres[g] += 1
        if p["release_year"] and 1920 <= p["release_year"] <= year + 1:
            decades[(p["release_year"] // 10) * 10] += 1
            rel_years.append(p["release_year"])

        t = p["t"]
        months[t.month - 1] += p["secs"]
        month_artists[t.month - 1][a] += 1
        if a not in first_play_in_year or t < first_play_in_year[a]:
            first_play_in_year[a] = t
        hours[t.hour] += 1
        wdays[t.weekday()] += p["secs"]
        d = t.date()
        day_plays[d] += 1
        day_secs[d] += p["secs"]
        day_artists[d][a] += 1

    # New discoveries: artists played in `year` that were never played in any earlier year
    prior_artists = {p["artist"] for p in all_plays if p["year"] < year}
    if prior_artists:
        new_arts = [
            (a, cnt, first_play_in_year[a])
            for a, cnt in art_plays.most_common()
            if a not in prior_artists
        ]
    else:
        new_arts = []

    # Monthly #1 artist ("Your year in chapters")
    monthly_top_artists = [
        mc.most_common(1)[0] if mc else None
        for mc in month_artists
    ]

    # Top Artist Sprint: cumulative monthly plays for Top 5 artists (Jan-Dec)
    top5_names = [a for a, _ in art_plays.most_common(5)]
    sprint_series = []
    for a in top5_names:
        running = 0
        pts = []
        for m_idx in range(12):
            running += month_artists[m_idx].get(a, 0)
            pts.append(running)
        sprint_series.append((a, pts))

    sprint_takeover = None
    if len(sprint_series) >= 2:
        prev_leader = None
        for m_idx in range(12):
            vals = [(pts[m_idx], a) for a, pts in sprint_series]
            best_v, best_a = max(vals, key=lambda x: x[0])
            if best_v == 0:
                continue
            if prev_leader is not None and best_a != prev_leader and best_a == top5_names[0]:
                sprint_takeover = m_idx
            prev_leader = best_a

    top_artist = art_plays.most_common(1)[0][0]
    top_first = min(p["t"] for p in cur if p["artist"] == top_artist)

    big_day, big_day_n = day_plays.most_common(1)[0]
    big_day_mins = day_secs[big_day] // 60
    big_day_top_art = day_artists[big_day].most_common(2)

    streak_len, streak_start, streak_end = longest_streak([p["t"].date() for p in cur])

    # All-time Hall of Fame (across all years in history)
    at_art = Counter()
    at_trk = Counter()
    at_art_thumb = {}
    at_art_fallback = {}
    for p in all_plays:
        a = p["artist"]
        at_art[a] += 1
        at_trk[(p["title"], a)] += 1
        if a not in at_art_thumb and p["artist_thumb"]:
            at_art_thumb[a] = p["artist_thumb"]
        if a not in at_art_fallback and p["album_thumb"]:
            at_art_fallback[a] = p["album_thumb"]

    min_yr = min(p["year"] for p in all_plays)
    max_yr = max(p["year"] for p in all_plays)

    return {
        "total_secs": sum(p["secs"] for p in cur),
        "plays": len(cur),
        "unique_artists": len(art_plays),
        "unique_albums": len(alb_plays),
        "unique_tracks": len(trk_plays),
        "active_days": len(day_plays),
        "top_artist": top_artist,
        "top_artist_plays": art_plays[top_artist],
        "top_artist_secs": art_secs[top_artist],
        "top_artist_first": top_first,
        "top_artists": art_plays.most_common(5),
        "top_albums": alb_plays.most_common(5),
        "top_tracks": trk_plays.most_common(5),
        "sprint_series": sprint_series,
        "sprint_takeover": sprint_takeover,
        "new_artists_count": len(new_arts),
        "top_new_artists": new_arts[:5],
        "monthly_top_artists": monthly_top_artists,
        "top_genres": genres.most_common(5),
        "decades": dict(sorted(decades.items())),
        "avg_release_year": round(sum(rel_years) / len(rel_years)) if rel_years else None,
        "months": months,
        "hours": hours,
        "peak_hour": max(range(24), key=lambda h: hours[h]),
        "peak_month": max(range(12), key=lambda m: months[m]),
        "top_wday": wdays.most_common(1)[0][0],
        "weekend_share": (wdays[5] + wdays[6]) / max(1, sum(wdays.values())),
        "big_day": (big_day, big_day_n, big_day_mins, big_day_top_art),
        "streak": (streak_len, streak_start, streak_end),
        "by_year_secs": dict(sorted(by_year_secs.items())),
        "by_year_plays": dict(sorted(by_year_plays.items())),
        "art_thumb": art_thumb,
        "art_fallback": art_fallback,
        "alb_thumb": alb_thumb,
        "trk_thumb": trk_thumb,
        "all_time": {
            "min_year": min_yr,
            "max_year": max_yr,
            "total_plays": len(all_plays),
            "total_secs": sum(p["secs"] for p in all_plays),
            "top_artists": at_art.most_common(5),
            "top_track": at_trk.most_common(1)[0] if at_trk else None,
            "art_thumb": at_art_thumb,
            "art_fallback": at_art_fallback,
        },
        # Full counters for Together comparisons
        "_art_counter": art_plays,
        "_trk_counter": trk_plays,
        "_genre_counter": genres,
        "_at_art_counter": at_art,
    }


def user_personality(s, year):
    peak = s["peak_hour"]
    plays = max(1, s["plays"])
    top_share = s["top_artist_plays"] / plays
    top_alb_share = s["top_albums"][0][1] / plays if s["top_albums"] else 0
    top_trk_plays = s["top_tracks"][0][1] if s["top_tracks"] else 0
    avg_plays_per_artist = plays / max(1, s["unique_artists"])
    new_art_share = s["new_artists_count"] / max(1, s["unique_artists"])
    distinct_monthly = len({m[0] for m in s["monthly_top_artists"] if m is not None})
    avg_yr = s.get("avg_release_year")

    # 1. Strong musical behavior traits first
    if top_share >= 0.22:
        return (
            "The Devotee",
            f"{s['top_artist']} owned nearly a quarter of your year. When something hits, you let it stay.",
        )
    if s["streak"][0] >= 12 and avg_plays_per_artist >= 25:
        return (
            "The Deep Diver",
            "You don't skim playlists—you live inside albums on repeat until you know every breath.",
        )
    if top_trk_plays >= 100 or (top_trk_plays / plays >= 0.05 and top_trk_plays >= 20):
        top_song = s["top_tracks"][0][0][0]
        return (
            "The Hit Repeater",
            f'Once a track hooks you—like "{top_song}"—the repeat button never stands a chance.',
        )
    if top_alb_share >= 0.14:
        return (
            "The Album Purist",
            "Front-to-back, track one to the finale. You still listen to records the way they were built.",
        )
    if avg_yr and (year - avg_yr) >= 15:
        return (
            "The Time Traveler",
            f"Your average track hails from {avg_yr}. Trends come and go—you stick with the classics.",
        )
    if s["new_artists_count"] >= 15 and new_art_share >= 0.35:
        return (
            "The Discovery Hunter",
            f"{s['new_artists_count']} brand-new artists entered your rotation this year. Always chasing the next find.",
        )
    if distinct_monthly >= 8:
        return (
            "The Chameleon",
            f"{distinct_monthly} different artists claimed your #1 spot across the year. Every month had its own soundtrack.",
        )
    if s["unique_artists"] >= 140:
        return (
            "The Explorer",
            "You roamed wide across the library and rarely let the queue sit still.",
        )

    # 2. Listening rhythm & schedule traits
    if s.get("weekend_share", 0) >= 0.45:
        return (
            "The Weekend Warrior",
            "Saturday and Sunday are when your speakers really come alive.",
        )
    if peak in (5, 6, 7, 8, 9):
        return (
            "The Morning Soundtrack",
            "Music starts your day before anything else does.",
        )
    if peak >= 22 or peak < 4:
        return (
            "The Night Owl",
            "Your favorite records come alive after dark.",
        )
    if peak in (16, 17, 18):
        return (
            "The Golden Hour Listener",
            "Late afternoon is your prime time—winding down the day with a curated rotation.",
        )
    return (
        "The Steady Rotation",
        "A tight, trusted bench of favorites with just enough new obsessions mixed in.",
    )


# ---------- together stats ----------
def cosine_sim(c1: Counter, c2: Counter) -> float:
    if not c1 or not c2:
        return 0.0
    keys = set(c1) & set(c2)
    dot = sum(c1[k] * c2[k] for k in keys)
    n1 = math.sqrt(sum(v * v for v in c1.values()))
    n2 = math.sqrt(sum(v * v for v in c2.values()))
    return dot / (n1 * n2) if n1 and n2 else 0.0


def compute_together_stats(name1, plays1, s1, name2, plays2, s2, year):
    c1_art, c2_art = s1["_art_counter"], s2["_art_counter"]
    c1_trk, c2_trk = s1["_trk_counter"], s2["_trk_counter"]
    c1_gen, c2_gen = s1["_genre_counter"], s2["_genre_counter"]

    shared_art_set = set(c1_art) & set(c2_art)
    shared_trk_set = set(c1_trk) & set(c2_trk)

    # Balanced joint score favors artists BOTH people genuinely listened to (geometric mean + volume)
    def joint_score(a):
        v1, v2 = c1_art[a], c2_art[a]
        return math.sqrt(v1 * v2) * 3 + (v1 + v2) * 0.15

    top_shared_artists = [
        (a, c1_art[a], c2_art[a])
        for a in sorted(shared_art_set, key=joint_score, reverse=True)[:5]
    ]

    def trk_joint_score(k):
        v1, v2 = c1_trk[k], c2_trk[k]
        return math.sqrt(v1 * v2) * 4 + (v1 + v2) * 0.1

    top_shared_tracks = [
        (k, c1_trk[k], c2_trk[k])
        for k in sorted(shared_trk_set, key=trk_joint_score, reverse=True)[:5]
    ]

    # Compatibility score (0-99): blend of log-weighted artist cosine, genre cosine, and overlap breadth
    log_a1 = Counter({k: math.log1p(v) for k, v in c1_art.items()})
    log_a2 = Counter({k: math.log1p(v) for k, v in c2_art.items()})
    art_cos = cosine_sim(log_a1, log_a2)
    gen_cos = cosine_sim(c1_gen, c2_gen)
    overlap_ratio = len(shared_art_set) / max(1, min(len(c1_art), len(c2_art)))
    compat = round(min(99, max(25, (0.45 * gen_cos + 0.35 * art_cos + 0.20 * overlap_ratio) * 100)))

    if compat >= 82:
        compat_label = "Same Wavelength"
        compat_desc = "Different volumes, remarkably similar DNA. Hand either of you the aux and nobody complains."
    elif compat >= 68:
        compat_label = "Harmonized Taste"
        compat_desc = "Strong overlap in your core favorites, with plenty of room to put each other onto new records."
    elif compat >= 52:
        compat_label = "Venn Diagram Sweet Spot"
        compat_desc = "A lively middle ground of shared favorites flanked by your own distinct worlds."
    else:
        compat_label = "Opposites Attract"
        compat_desc = "Two distinct soundtracks under one roof—making every shared obsession extra special."

    # Who listened first? Look at top shared 2026 artists:
    # Identify first-ever play (all-time) AND first play in target year
    fp_all_1, fp_all_2 = {}, {}
    fp_yr_1, fp_yr_2 = {}, {}
    for p in plays1:
        a, t = p["artist"], p["t"]
        if a not in fp_all_1 or t < fp_all_1[a]:
            fp_all_1[a] = t
        if p["year"] == year and (a not in fp_yr_1 or t < fp_yr_1[a]):
            fp_yr_1[a] = t
    for p in plays2:
        a, t = p["artist"], p["t"]
        if a not in fp_all_2 or t < fp_all_2[a]:
            fp_all_2[a] = t
        if p["year"] == year and (a not in fp_yr_2 or t < fp_yr_2[a]):
            fp_yr_2[a] = t

    # Prioritize artists brand-new to BOTH in `year`, then major shared artists in `year`
    discoveries = []
    candidates = sorted(shared_art_set, key=joint_score, reverse=True)
    for a in candidates:
        if c1_art[a] < 3 or c2_art[a] < 3:
            continue
        t1_all, t2_all = fp_all_1[a], fp_all_2[a]
        t1_yr, t2_yr = fp_yr_1[a], fp_yr_2[a]
        new_in_year = (t1_all.year == year and t2_all.year == year)
        discoveries.append(
            {
                "artist": a,
                "new_in_year": new_in_year,
                "c1": c1_art[a],
                "c2": c2_art[a],
                "first_yr_who": name1 if t1_yr <= t2_yr else name2,
                "first_yr_date": min(t1_yr, t2_yr),
                "second_yr_date": max(t1_yr, t2_yr),
                "gap_days": abs((t1_yr.date() - t2_yr.date()).days),
                "first_all_who": name1 if t1_all <= t2_all else name2,
                "first_all_year": min(t1_all, t2_all).year,
            }
        )
    # Sort so brand-new-in-year discoveries surface first, while keeping a balanced mix of both users
    new_ones = [d for d in discoveries if d["new_in_year"]][:3]
    returning = [d for d in discoveries if not d["new_in_year"]]
    # Ensure both users are represented nicely
    who_first_list = list(new_ones)
    for d in returning:
        if len(who_first_list) >= 5:
            break
        who_first_list.append(d)

    # Signature artists (top played by one, barely or never played by the other in `year`)
    sig1 = [
        (a, cnt)
        for a, cnt in c1_art.most_common()
        if c2_art.get(a, 0) <= 2
    ][:4]
    sig2 = [
        (a, cnt)
        for a, cnt in c2_art.most_common()
        if c1_art.get(a, 0) <= 2
    ][:4]

    # Shared genres
    shared_genres = sorted(
        set(c1_gen) & set(c2_gen),
        key=lambda g: -(math.sqrt(c1_gen[g] * c2_gen[g])),
    )[:4]

    # All-time combined (2020-present)
    at1, at2 = s1["_at_art_counter"], s2["_at_art_counter"]
    at_shared = set(at1) & set(at2)
    top_at_shared = [
        (a, at1[a], at2[a])
        for a in sorted(at_shared, key=lambda a: -(math.sqrt(at1[a] * at2[a]) * 3 + (at1[a] + at2[a]) * 0.2))[:5]
    ]

    # Merge thumbs
    art_thumb = {**s2["art_thumb"], **s1["art_thumb"]}
    art_fallback = {**s2["art_fallback"], **s1["art_fallback"]}
    trk_thumb = {**s2["trk_thumb"], **s1["trk_thumb"]}
    at_art_thumb = {**s2["all_time"]["art_thumb"], **s1["all_time"]["art_thumb"]}
    at_art_fallback = {**s2["all_time"]["art_fallback"], **s1["all_time"]["art_fallback"]}

    return {
        "name1": name1,
        "name2": name2,
        "s1": s1,
        "s2": s2,
        "combined_secs": s1["total_secs"] + s2["total_secs"],
        "combined_plays": s1["plays"] + s2["plays"],
        "shared_artists_count": len(shared_art_set),
        "shared_tracks_count": len(shared_trk_set),
        "compat_score": compat,
        "compat_label": compat_label,
        "compat_desc": compat_desc,
        "shared_genres": shared_genres,
        "top_shared_artists": top_shared_artists,
        "top_shared_tracks": top_shared_tracks,
        "who_first": who_first_list,
        "sig1": sig1,
        "sig2": sig2,
        "art_thumb": art_thumb,
        "art_fallback": art_fallback,
        "trk_thumb": trk_thumb,
        "all_time": {
            "min_year": min(s1["all_time"]["min_year"], s2["all_time"]["min_year"]),
            "max_year": max(s1["all_time"]["max_year"], s2["all_time"]["max_year"]),
            "combined_plays": s1["all_time"]["total_plays"] + s2["all_time"]["total_plays"],
            "combined_secs": s1["all_time"]["total_secs"] + s2["all_time"]["total_secs"],
            "shared_artists_count": len(at_shared),
            "top_shared_artists": top_at_shared,
            "art_thumb": at_art_thumb,
            "art_fallback": at_art_fallback,
        },
    }


# ---------- HTML rendering helpers ----------
def thumb_img(uri: str, alt: str, cls: str = "art") -> str:
    if uri:
        return f'<img class="{cls}" src="{uri}" alt="{e(alt)}" loading="lazy">'
    initial = (alt.strip()[:1] or "♪").upper()
    return f'<span class="{cls} ph" aria-hidden="true">{e(initial)}</span>'


def rank_list(items):
    """items: list of (label_html, count_str, thumb_uri, alt_text)"""
    out = []
    for i, (label_html, count_str, uri, alt) in enumerate(items, 1):
        img = thumb_img(uri, alt) if uri is not None else ""
        out.append(
            f'<li><span class="n">{i}</span>{img}'
            f'<span class="t">{label_html}</span>'
            f'<span class="c">{e(count_str)}</span></li>'
        )
    return "\n".join(out)


def card(cls, kicker, body, extra_bg=""):
    return (
        f'<section class="card {cls}">{extra_bg}'
        f'<div class="inner"><div class="kicker">{e(kicker)}</div>{body}</div></section>'
    )


def artist_uri(art: ArtworkFetcher, thumb_map, fallback_map, artist, size=160):
    return art.get_data_uri(thumb_map.get(artist, ""), size) or art.get_data_uri(
        fallback_map.get(artist, ""), size
    )


def build_individual_html(name, s, year, art: ArtworkFetcher):
    peak = s["peak_hour"]
    pm = s["peak_month"]
    ptitle, pdesc = user_personality(s, year)
    yrs = [y for y in s["by_year_secs"] if y <= year][-7:]
    prev = s["by_year_secs"].get(year - 1)

    # Pre-fetch needed artwork URIs
    hero_uri = artist_uri(art, s["art_thumb"], s["art_fallback"], s["top_artist"], size=320)

    cards = []

    # 1. Intro
    cards.append(
        f'''<section class="card c1">
<div class="blob" style="width:340px;height:340px;background:#06b6d4;top:-90px;right:-120px"></div>
<div class="blob" style="width:260px;height:260px;background:#ff4f9a;bottom:-70px;left:-90px"></div>
<div class="inner">
  <div class="kicker">Plexamp · {year}</div>
  <h1>{e(name)}, your year in music.</h1>
  <p class="muted">{plural(s["plays"], "play")} across {plural(s["unique_artists"], "artist")}. Tap or swipe to start.</p>
</div></section>'''
    )

    # 2. Total listening
    vs = ""
    if prev:
        d = (s["total_secs"] - prev) / prev * 100
        vs = f" That's {abs(d):.0f}% {'more' if d >= 0 else 'less'} than {year - 1}."
    mins = s["total_secs"] // 60
    cards.append(
        card(
            "c6",
            "Total listening",
            f'<div class="big">{mins:,}</div>'
            f'<h2>minutes</h2>'
            f'<p>{hrs(s["total_secs"])} hours · {plural(s["plays"], "play")} on {plural(s["active_days"], "day")}.{vs}</p>',
        )
    )

    # 3. #1 Artist (with hero artwork)
    top_a = s["top_artist"]
    top_pct = s["top_artist_plays"] / max(1, s["plays"]) * 100
    hero_html = f'<div class="hero-wrap">{thumb_img(hero_uri, top_a, "hero-art")}</div>' if hero_uri else ""
    cards.append(
        card(
            "c4",
            f"Your #1 artist of {year}",
            f'{hero_html}'
            f'<h1>{e(top_a)}.</h1>'
            f'<p>{plural(s["top_artist_plays"], "play")} ({hrs(s["top_artist_secs"])} hrs) — {top_pct:.0f}% of your year.</p>'
            f'<p class="muted">First play of {year}: {fmt_date(s["top_artist_first"])}.</p>',
            extra_bg='<div class="blob" style="width:300px;height:300px;background:#6366f1;top:-80px;right:-100px;opacity:.35"></div>',
        )
    )

    # 4. Top 5 Artists
    top_art_items = [
        (e(a), f"{n:,}", artist_uri(art, s["art_thumb"], s["art_fallback"], a, 160), a)
        for a, n in s["top_artists"]
    ]
    cards.append(
        card(
            "c8",
            "Top artists",
            f'<ol class="rank">{rank_list(top_art_items)}</ol>'
            f'<p class="muted">{plural(s["unique_artists"], "artist")} in all.</p>',
        )
    )

    # 4b. Top Artist Sprint (cumulative race Jan-Dec)
    sprint_colors = ["#14f195", "#ff4f9a", "#06b6d4", "#ffb627", "#a78bfa"]
    sprint_series = s["sprint_series"]
    if len(sprint_series) >= 2:
        if s["sprint_takeover"] is not None:
            sp_head = f'{top_a} took the lead in {MONTHS[s["sprint_takeover"]]}.'
        else:
            sp_head = f'{top_a} led from start to finish.'
        sp_legend = "".join(
            f'<div class="sp-item"><i style="background:{sprint_colors[i]}"></i>'
            f'<span>{e(a)}</span><b>{pts[-1]:,}</b></div>'
            for i, (a, pts) in enumerate(sprint_series)
        )
        cards.append(
            card(
                "c15",
                "Top artist sprint",
                f'<h2>{e(sp_head)}</h2>'
                f'<svg id="sprint" viewBox="0 0 340 185" width="100%"></svg>'
                f'<div class="sp-legend">{sp_legend}</div>',
            )
        )

    # 5. Top 5 Albums
    top_alb_items = [
        (
            f'{e(alb)}<small>{e(a)}</small>',
            f"{n:,}",
            art.get_data_uri(s["alb_thumb"].get((alb, a), ""), 160),
            alb,
        )
        for (alb, a), n in s["top_albums"]
    ]
    cards.append(
        card(
            "c12",
            "Top albums",
            f'<ol class="rank">{rank_list(top_alb_items)}</ol>'
            f'<p class="muted">{plural(s["unique_albums"], "album")} spun in {year}.</p>',
        )
    )

    # 6. Top 5 Songs
    top_trk_items = [
        (
            f'{e(t)}<small>{e(a)}</small>',
            f"{n:,}",
            art.get_data_uri(s["trk_thumb"].get((t, a), ""), 160),
            t,
        )
        for (t, a), n in s["top_tracks"]
    ]
    cards.append(
        card(
            "c11",
            "Top songs",
            f'<ol class="rank">{rank_list(top_trk_items)}</ol>'
            f'<p class="muted">{plural(s["unique_tracks"], "unique track")} played.</p>',
        )
    )

    # 6b. New Discoveries (artists never played on Plex before this year)
    if s["top_new_artists"]:
        new_art_items = [
            (
                f'{e(a)}<small>First played {fmt_date_short(first_t)}</small>',
                f"{n:,}",
                artist_uri(art, s["art_thumb"], s["art_fallback"], a, 160),
                a,
            )
            for a, n, first_t in s["top_new_artists"]
        ]
        cards.append(
            card(
                "c14",
                f"New discoveries · {year}",
                f'<h2>{plural(s["new_artists_count"], "brand-new artist")}.</h2>'
                f'<ol class="rank">{rank_list(new_art_items)}</ol>'
                f'<p class="muted">Artists you had never played on Plex before {year}.</p>',
            )
        )

    # 7. Top Genres & Release Decades
    genre_rows = []
    if s["top_genres"]:
        gmax = s["top_genres"][0][1]
        for g, cnt in s["top_genres"]:
            pct = max(12, round(cnt / gmax * 100))
            genre_rows.append(
                f'<div class="gbar"><div class="gmeta"><span>{e(g)}</span><span>{cnt:,}</span></div>'
                f'<div class="gtrack"><i style="width:{pct}%"></i></div></div>'
            )
    dec_items = list(s["decades"].items())
    dec_svg = '<svg id="decades" viewBox="0 0 340 120" width="100%"></svg>' if dec_items else ""
    avg_y = f'Average album year: <b>{s["avg_release_year"]}</b>.' if s["avg_release_year"] else ""
    cards.append(
        card(
            "c10",
            "Your sound & eras",
            f'<h2>{e(s["top_genres"][0][0]) if s["top_genres"] else "Eclectic mix"}.</h2>'
            f'<div class="gbars">{"".join(genre_rows)}</div>'
            f'{dec_svg}'
            f'<p class="muted">{avg_y}</p>',
            extra_bg='<div class="blob" style="width:280px;height:280px;background:#ec4899;bottom:-100px;right:-80px;opacity:.25"></div>',
        )
    )

    # 8. Biggest Day & Longest Streak
    b_day, b_n, b_mins, b_top = s["big_day"]
    b_who = " & ".join(f"{a} ({n})" for a, n in b_top)
    st_len, st_s, st_e = s["streak"]
    st_range = f"{fmt_date_short(st_s)} – {fmt_date_short(st_e)}" if st_s and st_e else ""
    cards.append(
        card(
            "c13",
            "Peak obsession",
            f'<div class="stat-grid">'
            f'  <div class="stat-box"><div class="subk">Biggest day</div><div class="big-sm">{b_n:,}</div>'
            f'  <p>plays on {fmt_date(b_day)} ({b_mins:,} min)</p>'
            f'  <p class="muted">Led by {e(b_who)}</p></div>'
            f'  <div class="stat-box"><div class="subk">Longest streak</div><div class="big-sm">{st_len}</div>'
            f'  <p>{"day" if st_len == 1 else "days"} in a row</p>'
            f'  <p class="muted">{e(st_range)}</p></div>'
            f'</div>',
        )
    )

    # 9. When You Press Play (full 24h)
    cards.append(
        card(
            "c3",
            "When you press play",
            f'<h2>Peak hour: {hour_label(peak)}.</h2>'
            f'<svg id="hours" viewBox="0 0 340 165" width="100%"></svg>'
            f'<p class="muted">{DAYS[s["top_wday"]]} is your biggest listening day.</p>',
        )
    )

    # 10. Month by Month
    cards.append(
        card(
            "c5",
            "Month by month",
            f'<h2>{MONTHS[pm]} was your biggest month.</h2>'
            f'<svg id="months" viewBox="0 0 340 170" width="100%"></svg>',
        )
    )

    # 10b. Your Year in Chapters (monthly #1 artist)
    active_chapters = [m for m in s["monthly_top_artists"] if m is not None]
    if len(active_chapters) >= 3:
        era_colors = [
            "#7c3aed", "#e11d48", "#0284c7", "#059669", "#ea580c", "#4f46e5",
            "#db2777", "#0f766e", "#b45309", "#1d4ed8", "#be123c", "#6d28d9",
        ]
        color_for = {}
        for item in active_chapters:
            a = item[0]
            if a not in color_for:
                color_for[a] = era_colors[len(color_for) % len(era_colors)]
        distinct_n = len(color_for)
        ch_head = (
            f'{distinct_n} artists defined your year.'
            if distinct_n <= 4
            else f'{distinct_n} artists took turns at #1.'
        )
        ch_cells = []
        for m_idx, item in enumerate(s["monthly_top_artists"]):
            m_abbr = MONTHS[m_idx][:3]
            is_peak = m_idx == pm
            cls = "ch-cell peak" if is_peak else ("ch-cell" if item else "ch-cell empty")
            if item:
                a, cnt = item
                col = color_for[a]
                ch_cells.append(
                    f'<div class="{cls}">'
                    f'<div class="ch-top"><span class="ch-m">{m_abbr}</span><span class="ch-c">{cnt:,}</span></div>'
                    f'<div class="ch-a"><i style="background:{col}"></i><span>{e(a)}</span></div>'
                    f'</div>'
                )
            else:
                ch_cells.append(
                    f'<div class="{cls}">'
                    f'<div class="ch-top"><span class="ch-m">{m_abbr}</span></div>'
                    f'<div class="ch-a"><span>—</span></div>'
                    f'</div>'
                )
        cards.append(
            card(
                "c16",
                "Your year in chapters",
                f'<h2>{e(ch_head)}</h2>'
                f'<div class="chapters">{"".join(ch_cells)}</div>'
                f'<p class="muted">Your #1 artist each month.</p>',
            )
        )

    # 11. Year Over Year
    if len(yrs) > 1:
        cards.append(
            card(
                "c7",
                "Year over year",
                f'<h2>Minutes by year</h2>'
                f'<svg id="years" viewBox="0 0 340 170" width="100%"></svg>',
            )
        )

    # 12. All-Time Hall of Fame (2020-2026)
    at = s["all_time"]
    at_items = [
        (e(a), f"{n:,}", artist_uri(art, at["art_thumb"], at["art_fallback"], a, 160), a)
        for a, n in at["top_artists"]
    ]
    at_trk_html = ""
    if at["top_track"]:
        (at_t, at_a), at_n = at["top_track"]
        at_trk_html = (
            f'<div class="pill-note dark">All-time #1 track: <b>{e(at_t)}</b> — {e(at_a)} ({at_n:,} plays)</div>'
        )
    cards.append(
        card(
            "c9",
            f'Hall of fame · {at["min_year"]}–{at["max_year"]}',
            f'<h2>{at["total_plays"]:,} all-time plays.</h2>'
            f'<ol class="rank">{rank_list(at_items)}</ol>'
            f'{at_trk_html}',
        )
    )

    # 13. Personality
    cards.append(
        card(
            "c10",
            "Your listening personality",
            f'<h1>{e(ptitle)}.</h1><p>{e(pdesc)}</p>',
            extra_bg='<div class="blob" style="width:380px;height:380px;background:#a78bfa;top:-100px;left:-120px;opacity:.55"></div>',
        )
    )

    # 14. Shareable Summary Card
    summ_art = "".join(f"<li>{e(a)}</li>" for a, _ in s["top_artists"][:5])
    top_song_t, top_song_a = s["top_tracks"][0][0] if s["top_tracks"] else ("—", "")
    sum_img = f'<div class="sum-head">{thumb_img(hero_uri, top_a, "sum-art")}<div><div class="sum-sub">#1 Artist</div><div class="sum-hero">{e(top_a)}</div></div></div>' if hero_uri else ""
    cards.append(
        f'''<section class="card c2"><div class="inner">
  <div class="kicker">{e(name)} · {year}</div>
  <div class="summary">
    {sum_img}
    <div><h3>Top artists</h3><ol>{summ_art}</ol></div>
    <div>
      <h3>Top song</h3><ol><li>{e(top_song_t)}</li><li class="sm-sub">{e(top_song_a)}</li></ol>
      <h3 style="margin-top:12px">Personality</h3><ol><li>{e(ptitle)}</li></ol>
      <h3 style="margin-top:12px">Peak hour</h3><ol><li>{hour_label(peak)}</li></ol>
    </div>
    <div class="wide">
      <span>Minutes<b>{mins:,}</b></span>
      <span>Plays<b>{s["plays"]:,}</b></span>
      <span>Days<b>{s["active_days"]}</b></span>
    </div>
  </div>
</div></section>'''
    )

    # Charts JS
    # Full 24h labels: 12a, 6a, 12p, 6p, 11p
    hl = [""] * 24
    hl[0], hl[6], hl[12], hl[18], hl[23] = "12a", "6a", "12p", "6p", "11p"
    charts = [
        f"bars2('hours',{json.dumps(hl)},{json.dumps(s['hours'])},{{color:'#0b0b0f',hiColor:'#fff',gap:2,hi:[{peak}],dim:.32,valLabel:v=>v}});"
    ]
    charts.append(
        f"bars2('months',{json.dumps(MON)},{json.dumps([round(m / 60, 1) for m in s['months']])},"
        f"{{color:'#c4b5fd',hiColor:'#fde68a',dim:.45,hi:[{pm}],valLabel:v=>Math.round(v).toLocaleString()+'m'}});"
    )
    if len(yrs) > 1:
        charts.append(
            f"bars2('years',{json.dumps([chr(39) + str(y)[2:] for y in yrs])},"
            f"{json.dumps([round(s['by_year_secs'][y] / 60) for y in yrs])},"
            f"{{color:'#93c5fd',hiColor:'#fde68a',dim:.48,hi:[{len(yrs) - 1}],valLabel:v=>v.toLocaleString()}});"
        )
    if dec_items:
        dec_labels = [f"{str(d)[2:]}s" for d, _ in dec_items]
        dec_vals = [v for _, v in dec_items]
        dec_hi = max(range(len(dec_vals)), key=lambda i: dec_vals[i])
        charts.append(
            f"bars2('decades',{json.dumps(dec_labels)},{json.dumps(dec_vals)},"
            f"{{color:'#a78bfa',hiColor:'#14f195',gap:10,dim:.5,hi:[{dec_hi}],valLabel:v=>Math.round(v/{s['plays']}*100)+'%'}});"
        )
    if len(sprint_series) >= 2:
        sp_payload = [
            {"vals": pts, "color": sprint_colors[i], "top": i == 0}
            for i, (_, pts) in enumerate(sprint_series)
        ]
        charts.append(f"sprintLines('sprint',{json.dumps(MON)},{json.dumps(sp_payload)});")

    title = f"{name}'s {year} in Music"
    return (
        HEAD.replace("__TITLE__", e(title))
        + '<main class="deck" id="deck">\n'
        + "\n".join(cards)
        + "\n</main>\n"
        + FOOT.replace("__CHARTS__", "\n  ".join(charts))
    )


def build_together_html(tg, year, art: ArtworkFetcher):
    n1, n2 = tg["name1"], tg["name2"]
    s1, s2 = tg["s1"], tg["s2"]
    m1 = s1["total_secs"] // 60
    m2 = s2["total_secs"] // 60
    comb_mins = m1 + m2
    p1_pct = round(m1 / max(1, comb_mins) * 100)
    p2_pct = 100 - p1_pct

    cards = []

    # 1. Intro
    cards.append(
        f'''<section class="card c1">
<div class="blob" style="width:340px;height:340px;background:#ff4f9a;top:-90px;right:-110px"></div>
<div class="blob" style="width:280px;height:280px;background:#14f195;bottom:-80px;left:-90px;opacity:.75"></div>
<div class="inner">
  <div class="kicker">Plexamp Together · {year}</div>
  <h1>{e(n1)} &amp; {e(n2)}, your year in music.</h1>
  <p class="muted">Two libraries of habits, one shared soundtrack. Tap or swipe to start.</p>
</div></section>'''
    )

    # 2. Combined Listening
    cards.append(
        card(
            "c6",
            "Under one roof",
            f'<div class="big">{comb_mins:,}</div>'
            f'<h2>combined minutes</h2>'
            f'<p>{hrs(tg["combined_secs"])} hours · {plural(tg["combined_plays"], "play")} together in {year}.</p>'
            f'<div class="split-bar">'
            f'  <div class="split-labels"><span>{e(n1)} · {s1["total_secs"]//60:,}m ({p1_pct}%)</span>'
            f'  <span>{e(n2)} · {s2["total_secs"]//60:,}m ({p2_pct}%)</span></div>'
            f'  <div class="split-track"><i style="width:{p1_pct}%"></i></div>'
            f'</div>',
        )
    )

    # 3. Compatibility Score
    g_pills = "".join(f'<span class="pill">{e(g)}</span>' for g in tg["shared_genres"])
    cards.append(
        card(
            "c4",
            "Music compatibility",
            f'<div class="big" style="color:#14f195">{tg["compat_score"]}%</div>'
            f'<h2>{e(tg["compat_label"])}.</h2>'
            f'<p>{e(tg["compat_desc"])}</p>'
            f'<p class="muted">{plural(tg["shared_artists_count"], "shared artist")} · {plural(tg["shared_tracks_count"], "shared track")} in {year}.</p>'
            f'<div class="pills">{g_pills}</div>',
            extra_bg='<div class="blob" style="width:300px;height:300px;background:#14f195;top:-110px;left:-100px;opacity:.2"></div>',
        )
    )

    # 4. Shared Obsessions (Top Shared Artists)
    sh_art_items = [
        (
            f'{e(a)}<small>{e(n1)}: {c1:,} · {e(n2)}: {c2:,}</small>',
            f"{c1 + c2:,}",
            artist_uri(art, tg["art_thumb"], tg["art_fallback"], a, 160),
            a,
        )
        for a, c1, c2 in tg["top_shared_artists"]
    ]
    cards.append(
        card(
            "c8",
            "Shared obsessions",
            f'<h2>Artists you both spun.</h2>'
            f'<ol class="rank">{rank_list(sh_art_items)}</ol>',
        )
    )

    # 5. Shared Soundtrack (Top Shared Tracks)
    sh_trk_items = [
        (
            f'{e(t)}<small>{e(a)} · {e(n1)} {c1} · {e(n2)} {c2}</small>',
            f"{c1 + c2:,}",
            art.get_data_uri(tg["trk_thumb"].get((t, a), ""), 160),
            t,
        )
        for (t, a), c1, c2 in tg["top_shared_tracks"]
    ]
    cards.append(
        card(
            "c11",
            "Your shared soundtrack",
            f'<h2>Songs on both queues.</h2>'
            f'<ol class="rank">{rank_list(sh_trk_items)}</ol>',
        )
    )

    # 6. Who Listened First?
    wf_rows = []
    for d in tg["who_first"]:
        uri = artist_uri(art, tg["art_thumb"], tg["art_fallback"], d["artist"], 120)
        badge = f'NEW IN {year}' if d["new_in_year"] else f'FIRST IN {year}'
        if d["gap_days"] == 0:
            sub = f'Same day! Both played {fmt_date_short(d["first_yr_date"])}'
        else:
            sub = f'{d["first_yr_who"]} first ({fmt_date_short(d["first_yr_date"])}) · {d["gap_days"]}d ahead'
        wf_rows.append(
            f'<div class="wf-row">{thumb_img(uri, d["artist"])}'
            f'<div class="wf-t"><div class="wf-name">{e(d["artist"])} <span class="badge">{badge}</span></div>'
            f'<div class="wf-sub">{e(sub)}</div></div></div>'
        )
    cards.append(
        card(
            "c10",
            "Who pressed play first?",
            f'<h2>Trendsetters of {year}.</h2>'
            f'<div class="wf-list">{"".join(wf_rows)}</div>',
            extra_bg='<div class="blob" style="width:280px;height:280px;background:#06b6d4;bottom:-90px;right:-90px;opacity:.25"></div>',
        )
    )

    # 7. Signature Worlds (Where you diverge)
    sig1_html = "".join(f'<li><span>{e(a)}</span><b>{c:,}</b></li>' for a, c in tg["sig1"])
    sig2_html = "".join(f'<li><span>{e(a)}</span><b>{c:,}</b></li>' for a, c in tg["sig2"])
    cards.append(
        card(
            "c3",
            "Your own corners",
            f'<h2>Where your tastes diverge.</h2>'
            f'<div class="duo-cols">'
            f'  <div class="duo-box"><h3>Only {e(n1)}</h3><ul>{sig1_html}</ul></div>'
            f'  <div class="duo-box"><h3>Only {e(n2)}</h3><ul>{sig2_html}</ul></div>'
            f'</div>'
            f'<p class="muted">Top {year} artists the other barely touched.</p>',
        )
    )

    # 8. Rhythm Comparison (When You Both Listen)
    cards.append(
        card(
            "c5",
            "Daily rhythms",
            f'<h2>{e(n1)} peaks at {hour_label(s1["peak_hour"])}. {e(n2)} peaks at {hour_label(s2["peak_hour"])}.</h2>'
            f'<div class="legend"><span><i style="background:#06b6d4"></i>{e(n1)}</span>'
            f'<span><i style="background:#ff4f9a"></i>{e(n2)}</span></div>'
            f'<svg id="duo_hours" viewBox="0 0 340 165" width="100%"></svg>'
            f'<p class="muted">Normalized by each person\'s total plays so you can compare schedules.</p>',
        )
    )

    # 9. All-Time Shared Hall of Fame
    at = tg["all_time"]
    at_items = [
        (
            f'{e(a)}<small>{e(n1)}: {c1:,} · {e(n2)}: {c2:,}</small>',
            f"{c1 + c2:,}",
            artist_uri(art, at["art_thumb"], at["art_fallback"], a, 160),
            a,
        )
        for a, c1, c2 in at["top_shared_artists"]
    ]
    cards.append(
        card(
            "c9",
            f'All-time together · {at["min_year"]}–{at["max_year"]}',
            f'<h2>{at["combined_plays"]:,} combined plays.</h2>'
            f'<ol class="rank">{rank_list(at_items)}</ol>'
            f'<p class="muted">{hrs(at["combined_secs"])} total hours · {plural(at["shared_artists_count"], "shared artist")} all-time.</p>',
        )
    )

    # 10. Together Summary Poster
    top_sh = "".join(f"<li>{e(a)}</li>" for a, _, _ in tg["top_shared_artists"][:5])
    top_sh_a = tg["top_shared_artists"][0][0] if tg["top_shared_artists"] else ""
    sh_uri = artist_uri(art, tg["art_thumb"], tg["art_fallback"], top_sh_a, 240) if top_sh_a else ""
    sum_img = f'<div class="sum-head">{thumb_img(sh_uri, top_sh_a, "sum-art")}<div><div class="sum-sub">Top Shared Artist</div><div class="sum-hero">{e(top_sh_a)}</div></div></div>' if sh_uri else ""
    cards.append(
        f'''<section class="card c2"><div class="inner">
  <div class="kicker">{e(n1)} &amp; {e(n2)} · {year}</div>
  <div class="summary">
    {sum_img}
    <div><h3>Shared artists</h3><ol>{top_sh}</ol></div>
    <div>
      <h3>Compatibility</h3><ol><li>{tg["compat_score"]}% — {e(tg["compat_label"])}</li></ol>
      <h3 style="margin-top:12px">{e(n1)}'s #1</h3><ol><li>{e(s1["top_artist"])}</li></ol>
      <h3 style="margin-top:12px">{e(n2)}'s #1</h3><ol><li>{e(s2["top_artist"])}</li></ol>
    </div>
    <div class="wide">
      <span>Minutes<b>{comb_mins:,}</b></span>
      <span>Shared Artists<b>{tg["shared_artists_count"]}</b></span>
      <span>Shared Songs<b>{tg["shared_tracks_count"]}</b></span>
    </div>
  </div>
</div></section>'''
    )

    # Normalized 24h overlay chart
    hl = [""] * 24
    hl[0], hl[6], hl[12], hl[18], hl[23] = "12a", "6a", "12p", "6p", "11p"
    h1_pct = [round(v / max(1, s1["plays"]) * 100, 2) for v in s1["hours"]]
    h2_pct = [round(v / max(1, s2["plays"]) * 100, 2) for v in s2["hours"]]
    charts = (
        f"duoBars('duo_hours',{json.dumps(hl)},{json.dumps(h1_pct)},{json.dumps(h2_pct)},"
        f"{{c1:'#06b6d4',c2:'#ff4f9a'}});"
    )

    title = f"{n1} & {n2}'s {year} in Music"
    return (
        HEAD.replace("__TITLE__", e(title))
        + '<main class="deck" id="deck">\n'
        + "\n".join(cards)
        + "\n</main>\n"
        + FOOT.replace("__CHARTS__", charts)
    )


def build_index_html(entries, year):
    """Lightweight launcher linking to individual & together HTML files."""
    links = []
    for label, sub, href, bg, fg in entries:
        links.append(
            f'<a class="tile" href="{e(href)}" style="background:{bg};color:{fg}">'
            f'<span class="tl">{e(label)}</span><span class="ts">{e(sub)}</span></a>'
        )
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Plex Music Wrapped · {year}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Archivo+Black&family=Inter:wght@400;600;800&display=swap" rel="stylesheet">
<style>
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{min-height:100vh;background:#0b0b0f;color:#fff;font-family:Inter,system-ui,sans-serif;display:flex;align-items:center;justify-content:center;padding:32px 20px}}
  main{{width:100%;max-width:440px;display:flex;flex-direction:column;gap:16px}}
  .kicker{{font-weight:800;font-size:13px;letter-spacing:.14em;text-transform:uppercase;color:#14f195}}
  h1{{font-family:"Archivo Black",Inter,sans-serif;font-size:44px;line-height:.95;margin-bottom:8px}}
  .tile{{display:flex;flex-direction:column;gap:4px;padding:22px 24px;border-radius:20px;text-decoration:none;transition:transform .15s}}
  .tile:hover{{transform:translateY(-2px)}}
  .tl{{font-family:"Archivo Black",Inter,sans-serif;font-size:26px;line-height:1.05}}
  .ts{{font-size:14px;font-weight:600;opacity:.8}}
</style>
</head>
<body>
<main>
  <div class="kicker">Plexamp · {year}</div>
  <h1>Music Wrapped.</h1>
  {"".join(links)}
</main>
</body>
</html>'''


# ---------- shared HTML/CSS/JS template ----------
HEAD = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>__TITLE__</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Archivo+Black&family=Inter:wght@400;600;800&display=swap" rel="stylesheet">
<style>
  :root{--ink:#0b0b0f}
  *{box-sizing:border-box;margin:0;padding:0}
  html,body{height:100%;background:#000;color:#fff;font-family:Inter,system-ui,sans-serif;overflow:hidden}
  .deck{position:fixed;inset:0;display:flex;overflow-x:auto;overflow-y:hidden;scroll-snap-type:x mandatory;scrollbar-width:none;-webkit-overflow-scrolling:touch}
  .deck::-webkit-scrollbar{display:none}
  .card{flex:0 0 100%;min-width:0;height:100%;scroll-snap-align:start;scroll-snap-stop:always;position:relative;overflow:hidden;display:flex;justify-content:center}
  .inner{width:100%;max-width:480px;height:100%;padding:calc(52px + env(safe-area-inset-top)) 26px calc(86px + env(safe-area-inset-bottom));display:flex;flex-direction:column;justify-content:center;gap:14px;position:relative;z-index:2}
  .kicker{font-weight:800;font-size:12px;letter-spacing:.14em;text-transform:uppercase;opacity:.82}
  h1,h2,.big,.big-sm{font-family:"Archivo Black",Inter,sans-serif;line-height:.96;letter-spacing:-.01em}
  h1{font-size:clamp(38px,11vw,62px)}
  h2{font-size:clamp(26px,7.5vw,38px)}
  .big{font-size:clamp(66px,21vw,116px)}
  .big-sm{font-size:clamp(46px,13vw,64px)}
  p{font-size:17px;line-height:1.4;font-weight:600}
  .muted{opacity:.78;font-weight:400;font-size:14px}

  /* Artwork */
  .hero-wrap{margin-bottom:4px}
  .hero-art{width:136px;height:136px;border-radius:20px;object-fit:cover;box-shadow:0 16px 38px rgba(0,0,0,.45);display:block}
  .art{width:44px;height:44px;border-radius:9px;object-fit:cover;flex:none;box-shadow:0 4px 12px rgba(0,0,0,.22)}
  .art.ph,.hero-art.ph,.sum-art.ph{display:inline-flex;align-items:center;justify-content:center;background:rgba(255,255,255,.15);font-family:"Archivo Black";font-size:18px}

  /* Ranked lists */
  ol.rank{list-style:none;display:flex;flex-direction:column;gap:10px}
  ol.rank li{display:flex;align-items:center;gap:12px;font-weight:800;font-size:17px;line-height:1.2}
  ol.rank .n{font-family:"Archivo Black";font-size:24px;min-width:24px;flex:none;opacity:.9}
  ol.rank .t{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis}
  ol.rank .t small{display:block;font-weight:500;font-size:13px;opacity:.78;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  ol.rank .c{font-weight:700;font-size:13px;opacity:.85;flex:none}

  /* Genre bars */
  .gbars{display:flex;flex-direction:column;gap:8px}
  .gbar .gmeta{display:flex;justify-content:space-between;font-size:13px;font-weight:700;margin-bottom:3px}
  .gbar .gtrack{height:8px;border-radius:99px;background:rgba(255,255,255,.14);overflow:hidden}
  .gbar .gtrack i{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,#14f195,#06b6d4)}

  /* Peak obsession grid */
  .stat-grid{display:flex;flex-direction:column;gap:14px}
  .stat-box{background:rgba(0,0,0,.22);border-radius:18px;padding:18px 20px;display:flex;flex-direction:column;gap:4px}
  .subk{font-size:11px;font-weight:800;letter-spacing:.12em;text-transform:uppercase;opacity:.8}

  /* Pills & Hall of Fame note */
  .pills{display:flex;flex-wrap:wrap;gap:8px;margin-top:2px}
  .pill{display:inline-block;padding:6px 12px;border-radius:999px;background:rgba(255,255,255,.14);font-weight:800;font-size:12px}
  .pill-note{background:rgba(255,255,255,.1);border-radius:14px;padding:12px 14px;font-size:14px;line-height:1.35;font-weight:500}
  .pill-note.dark{background:rgba(0,0,0,.14)}

  /* Year in chapters (monthly #1 artist grid) */
  .chapters{display:grid;grid-template-columns:1fr 1fr;gap:7px}
  .ch-cell{background:rgba(0,0,0,.09);border-radius:12px;padding:7px 10px;display:flex;flex-direction:column;gap:2px;min-width:0}
  .ch-cell.peak{background:rgba(0,0,0,.16);box-shadow:inset 0 0 0 2px var(--ink)}
  .ch-cell.empty{opacity:.45}
  .ch-top{display:flex;justify-content:space-between;align-items:baseline;font-size:10px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;opacity:.72}
  .ch-c{letter-spacing:0;font-variant-numeric:tabular-nums}
  .ch-a{display:flex;align-items:center;gap:6px;font-size:13.5px;font-weight:800;line-height:1.2;min-width:0}
  .ch-a i{width:8px;height:8px;border-radius:50%;flex:none}
  .ch-a span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

  /* Top Artist Sprint */
  .sp-legend{display:grid;grid-template-columns:1fr 1fr;gap:6px 12px}
  .sp-item{display:flex;align-items:center;gap:7px;font-size:12.5px;font-weight:700;min-width:0}
  .sp-item i{width:10px;height:10px;border-radius:50%;flex:none}
  .sp-item span{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .sp-item b{opacity:.72;font-variant-numeric:tabular-nums;flex:none}
  .sp-line{fill:none;stroke-linecap:round;stroke-linejoin:round;stroke-dasharray:1000;stroke-dashoffset:1000;transition:stroke-dashoffset 1.2s cubic-bezier(.22,1,.36,1)}
  .card.on .sp-line{stroke-dashoffset:0}

  @media (max-height:740px){
    .inner{padding:calc(44px + env(safe-area-inset-top)) 22px calc(76px + env(safe-area-inset-bottom));gap:10px}
    .hero-art{width:110px;height:110px;border-radius:16px}
    .art{width:38px;height:38px}
    ol.rank{gap:8px}
    ol.rank li{font-size:15px}
    ol.rank .n{font-size:20px;min-width:20px}
    .chapters{gap:5px}
    .ch-cell{padding:5px 8px}
    .ch-a{font-size:12.5px}
  }

  /* Split bar (Together) */
  .split-bar{display:flex;flex-direction:column;gap:6px;margin-top:6px}
  .split-labels{display:flex;justify-content:space-between;font-size:13px;font-weight:800}
  .split-track{height:12px;border-radius:99px;background:rgba(0,0,0,.18);overflow:hidden}
  .split-track i{display:block;height:100%;background:var(--ink);border-radius:99px}

  /* Who listened first */
  .wf-list{display:flex;flex-direction:column;gap:10px}
  .wf-row{display:flex;align-items:center;gap:12px;background:rgba(255,255,255,.07);padding:10px 12px;border-radius:14px}
  .wf-t{flex:1;min-width:0}
  .wf-name{font-weight:800;font-size:15px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
  .wf-sub{font-size:13px;opacity:.78;margin-top:2px}
  .badge{font-size:10px;font-weight:800;letter-spacing:.08em;padding:2px 7px;border-radius:99px;background:#14f195;color:#0b0b0f}

  /* Signature divergence */
  .duo-cols{display:grid;grid-template-columns:1fr 1fr;gap:12px}
  .duo-box{background:rgba(0,0,0,.12);border-radius:16px;padding:14px}
  .duo-box h3{font-size:11px;font-weight:800;letter-spacing:.12em;text-transform:uppercase;margin-bottom:10px;opacity:.78}
  .duo-box ul{list-style:none;display:flex;flex-direction:column;gap:8px}
  .duo-box li{display:flex;justify-content:space-between;gap:6px;font-size:14px;font-weight:800;line-height:1.2}
  .duo-box li b{opacity:.75;font-weight:700;flex:none}

  /* Legend */
  .legend{display:flex;gap:16px;font-size:13px;font-weight:700}
  .legend span{display:inline-flex;align-items:center;gap:6px}
  .legend i{width:10px;height:10px;border-radius:3px;display:inline-block}

  svg text{font-family:Inter;font-weight:600}
  .blob{position:absolute;border-radius:50%;filter:blur(2px);z-index:1;pointer-events:none}

  /* Palettes */
  .c1{background:#1e1b4b}.c2{background:#14f195;color:var(--ink)}.c3{background:#ff4f9a;color:var(--ink)}
  .c4{background:#0f172a}.c5{background:#3b1d70}.c6{background:#ffb627;color:var(--ink)}
  .c7{background:#2563eb}.c8{background:#d6ff3f;color:var(--ink)}.c9{background:#ff6b35;color:var(--ink)}
  .c10{background:#111827}.c11{background:#7c3aed}.c12{background:#06b6d4;color:var(--ink)}
  .c13{background:#f43f5e}.c14{background:#14f195;color:var(--ink)}.c15{background:#0b0b0f}.c16{background:#fde047;color:var(--ink)}

  /* Chrome */
  .bars{position:fixed;top:calc(12px + env(safe-area-inset-top));left:50%;transform:translateX(-50%);width:min(440px,calc(100% - 32px));display:flex;gap:4px;z-index:10}
  .bars span{flex:1;height:3px;border-radius:2px;background:rgba(255,255,255,.32);overflow:hidden}
  .bars span i{display:block;height:100%;width:0;background:#fff;transition:width .3s}
  .nav{position:fixed;bottom:calc(18px + env(safe-area-inset-bottom));left:50%;transform:translateX(-50%);display:flex;gap:12px;z-index:10}
  .nav button{appearance:none;border:0;border-radius:999px;padding:11px 20px;font:800 14px Inter;background:rgba(0,0,0,.58);color:#fff;backdrop-filter:blur(8px);cursor:pointer;white-space:nowrap}
  .nav button:disabled{opacity:.3}
  .tap{position:fixed;top:54px;bottom:84px;width:28%;z-index:5}
  .tap.l{left:0}.tap.r{right:0}

  /* Summary poster */
  .summary{background:rgba(255,255,255,.22);color:var(--ink);border-radius:22px;padding:20px;display:grid;grid-template-columns:1fr 1fr;gap:14px 12px;border:2px solid rgba(0,0,0,.1)}
  .sum-head{grid-column:1/-1;display:flex;align-items:center;gap:14px;padding-bottom:12px;border-bottom:2px solid rgba(0,0,0,.12)}
  .sum-art{width:64px;height:64px;border-radius:14px;object-fit:cover;flex:none;box-shadow:0 8px 20px rgba(0,0,0,.22)}
  .sum-sub{font-size:11px;font-weight:800;letter-spacing:.12em;text-transform:uppercase;opacity:.7}
  .sum-hero{font-family:"Archivo Black";font-size:22px;line-height:1.05}
  .summary h3{font:800 11px Inter;letter-spacing:.12em;text-transform:uppercase;margin-bottom:5px;opacity:.7}
  .summary li{list-style:none;font-weight:800;font-size:13.5px;line-height:1.35}
  .summary li.sm-sub{font-weight:500;font-size:12px;opacity:.75}
  .summary .wide{grid-column:1/-1;display:flex;justify-content:space-between;align-items:end;border-top:2px solid rgba(0,0,0,.12);padding-top:12px}
  .summary .wide span{font-size:12px;font-weight:700}
  .summary .wide b{font-family:"Archivo Black";font-size:24px;display:block;line-height:1.1}

  @media (prefers-reduced-motion:no-preference){
    .card .inner>*{opacity:0;transform:translateY(14px);transition:opacity .45s,transform .45s}
    .card.on .inner>*{opacity:1;transform:none}
    .card.on .inner>*:nth-child(2){transition-delay:.1s}
    .card.on .inner>*:nth-child(3){transition-delay:.2s}
    .card.on .inner>*:nth-child(4){transition-delay:.3s}
    .card.on .inner>*:nth-child(5){transition-delay:.4s}
    .card.on .inner>*:nth-child(6){transition-delay:.5s}
  }
</style>
</head>
<body>
<div class="bars" id="bars"></div>
<div class="tap l" id="tapL" aria-hidden="true"></div>
<div class="tap r" id="tapR" aria-hidden="true"></div>

'''

FOOT = r'''

<div class="nav">
  <button id="prev" type="button" aria-label="Previous card">← Back</button>
  <button id="next" type="button" aria-label="Next card">Next →</button>
</div>

<script>
(function(){
  const deck=document.getElementById('deck');
  const cards=[...deck.querySelectorAll('.card')];
  const bars=document.getElementById('bars');
  cards.forEach(()=>{const s=document.createElement('span');s.appendChild(document.createElement('i'));bars.appendChild(s)});
  const fills=[...bars.querySelectorAll('i')];
  let idx=0;
  function go(i){i=Math.max(0,Math.min(cards.length-1,i));cards[i].scrollIntoView({behavior:'smooth',inline:'start',block:'nearest'})}
  function update(i){
    idx=i;
    fills.forEach((f,k)=>f.style.width=k<=i?'100%':'0');
    cards.forEach((c,k)=>c.classList.toggle('on',k===i));
    document.getElementById('prev').disabled=i===0;
    document.getElementById('next').textContent=i===cards.length-1?'Replay ↺':'Next →';
  }
  const io=new IntersectionObserver(es=>{es.forEach(e=>{if(e.isIntersecting&&e.intersectionRatio>.6)update(cards.indexOf(e.target))})},{root:deck,threshold:[.6]});
  cards.forEach(c=>io.observe(c));
  document.getElementById('prev').onclick=()=>go(idx-1);
  document.getElementById('next').onclick=()=>go(idx===cards.length-1?0:idx+1);
  document.getElementById('tapL').onclick=()=>go(idx-1);
  document.getElementById('tapR').onclick=()=>go(idx+1);
  addEventListener('keydown',e=>{if(e.key==='ArrowRight'||e.key===' '){e.preventDefault();go(idx+1)}if(e.key==='ArrowLeft'){e.preventDefault();go(idx-1)}});
  update(0);

  const NS='http://www.w3.org/2000/svg';
  function el(t,a,p){const n=document.createElementNS(NS,t);for(const k in a)n.setAttribute(k,a[k]);p.appendChild(n);return n}
  function bars2(id,labels,vals,opt){
    const s=document.getElementById(id);if(!s)return;
    const W=340,H=+s.getAttribute('viewBox').split(' ')[3],top=22,bot=22;
    const n=vals.length,gap=opt.gap??6,bw=(W-gap*(n-1))/n,max=Math.max(...vals,1);
    vals.forEach((v,i)=>{
      const h=v>0?Math.max(3,(H-top-bot)*v/max):2,x=i*(bw+gap),y=H-bot-h;
      const hi=opt.hi&&opt.hi.includes(i);
      el('rect',{x,y,width:bw,height:h,rx:Math.min(4,bw/3),fill:hi?opt.hiColor:opt.color,opacity:hi?1:opt.dim??.55},s);
      if(labels[i])el('text',{x:i===0?x:(i===n-1?x+bw:x+bw/2),y:H-6,'text-anchor':i===0?'start':(i===n-1?'end':'middle'),'font-size':opt.fs||11,fill:'currentColor',opacity:.85},s).textContent=labels[i];
      if(hi&&opt.valLabel)el('text',{x:Math.min(W-18,Math.max(18,x+bw/2)),y:y-6,'text-anchor':'middle','font-size':11,'font-weight':800,fill:'currentColor'},s).textContent=opt.valLabel(v);
    });
  }
  function duoBars(id,labels,v1,v2,opt){
    const s=document.getElementById(id);if(!s)return;
    const W=340,H=+s.getAttribute('viewBox').split(' ')[3],top=14,bot=22;
    const n=v1.length,gap=3,gw=(W-gap*(n-1))/n,bw=(gw-1)/2,max=Math.max(...v1,...v2,1);
    for(let i=0;i<n;i++){
      const gx=i*(gw+gap);
      const h1=v1[i]>0?Math.max(2,(H-top-bot)*v1[i]/max):1;
      const h2=v2[i]>0?Math.max(2,(H-top-bot)*v2[i]/max):1;
      el('rect',{x:gx,y:H-bot-h1,width:bw,height:h1,rx:1.5,fill:opt.c1,opacity:.9},s);
      el('rect',{x:gx+bw+1,y:H-bot-h2,width:bw,height:h2,rx:1.5,fill:opt.c2,opacity:.9},s);
      if(labels[i])el('text',{x:i===0?gx:(i===n-1?gx+gw:gx+gw/2),y:H-6,'text-anchor':i===0?'start':(i===n-1?'end':'middle'),'font-size':11,fill:'currentColor',opacity:.85},s).textContent=labels[i];
    }
  }
  function sprintLines(id,labels,series){
    const s=document.getElementById(id);if(!s)return;
    const W=340,H=+s.getAttribute('viewBox').split(' ')[3],top=14,bot=22,left=8,right=28;
    const max=Math.max(1,...series.flatMap(d=>d.vals));
    const pw=W-left-right,ph=H-top-bot,n=labels.length;
    [0,.5,1].forEach(f=>{
      const y=top+ph*(1-f);
      el('line',{x1:left,y1:y,x2:W-right,y2:y,stroke:'rgba(255,255,255,.14)','stroke-dasharray':f===0?'':'3 3'},s);
      if(f>0)el('text',{x:W-2,y:y+3,'text-anchor':'end','font-size':9,fill:'rgba(255,255,255,.5)'},s).textContent=Math.round(max*f).toLocaleString();
    });
    labels.forEach((lb,i)=>{
      const x=left+(pw*i)/(n-1);
      el('text',{x,y:H-5,'text-anchor':'middle','font-size':10,fill:'rgba(255,255,255,.7)'},s).textContent=lb;
    });
    [...series].reverse().forEach(d=>{
      const pts=d.vals.map((v,i)=>[left+(pw*i)/(n-1),top+ph*(1-v/max)]);
      const path=pts.map((p,i)=>(i===0?'M':'L')+p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ');
      el('path',{d:path,stroke:d.color,'stroke-width':d.top?3.4:2.3,class:'sp-line',opacity:d.top?1:.82},s);
      const last=pts[pts.length-1];
      el('circle',{cx:last[0],cy:last[1],r:d.top?4.2:3,fill:d.color},s);
    });
  }
  __CHARTS__
})();
</script>
</body>
</html>
'''


def main():
    load_dotenv()

    p = argparse.ArgumentParser(
        description="Generate Spotify Wrapped style static HTML pages from Plex native music history."
    )
    p.add_argument("--plex-url", default=os.environ.get("PLEX_URL"), help="Plex server URL (or PLEX_URL in .env)")
    p.add_argument("--plex-token", default=os.environ.get("PLEX_TOKEN"), help="Plex token (or PLEX_TOKEN in .env)")
    p.add_argument(
        "--insecure",
        action="store_true",
        default=os.environ.get("PLEX_INSECURE", "").lower() in ("1", "true", "yes"),
        help="Disable TLS certificate verification (for self-signed local certs)",
    )
    p.add_argument("--year", type=int, default=dt.date.today().year, help="Year to recap (default: current year)")
    p.add_argument(
        "--users",
        help='Optional comma list of accountID/username=DisplayName, e.g. "1=Alice,2=Bob" (default: all active users)',
    )
    p.add_argument("--exclude-artists", default="", help="Comma list of artists to exclude")
    p.add_argument("--night-cutoff", type=int, help="Optional: drop plays from this hour (0-23) until 5 AM")
    p.add_argument("--tz", help="IANA timezone, e.g. America/Los_Angeles (default: local)")
    p.add_argument("--refresh", action="store_true", help="Re-fetch music history and metadata from Plex")
    p.add_argument("--inspect", action="store_true", help="Print discovered Plex accounts and listening summary, then exit")
    p.add_argument("--no-artwork", action="store_true", help="Skip fetching/embedding album & artist artwork")
    p.add_argument(
        "--cache",
        default="data/plex_music_cache.json",
        help="Path to local Plex history cache JSON (default: data/plex_music_cache.json)",
    )
    p.add_argument("--out", default="wrapped", help="Output directory (default: wrapped)")
    args = p.parse_args()

    if args.refresh or not os.path.exists(args.cache):
        if not args.plex_url or not args.plex_token:
            p.error(
                f"Cache not found ({args.cache}) or --refresh requested; "
                "set PLEX_URL and PLEX_TOKEN in .env or pass --plex-url and --plex-token."
            )
        cache = fetch_plex_cache(args.plex_url, args.plex_token, args.cache, insecure=args.insecure)
    else:
        with open(args.cache, encoding="utf-8") as f:
            cache = json.load(f)

    accounts = cache.get("accounts", {})
    plex_url = args.plex_url or cache.get("plex_url")

    by_account = enrich_history(
        cache["history"],
        cache.get("tracks", {}),
        cache.get("artists", {}),
        args.tz,
        args.exclude_artists.split(","),
        args.night_cutoff,
    )

    if args.inspect:
        print_inspect_summary(cache, by_account, args.year)
        return

    user_list = parse_user_map(args.users, accounts)
    if not user_list:
        p.error("No matching users found.")

    art = ArtworkFetcher(
        plex_url,
        args.plex_token,
        insecure=args.insecure,
        enabled=not args.no_artwork,
    )
    if not args.no_artwork and not art.enabled:
        print("NOTE: PLEX_URL/PLEX_TOKEN not set; skipping artwork embedding.", file=sys.stderr)

    os.makedirs(args.out, exist_ok=True)
    generated = []
    index_entries = []
    palettes = [("#ffb627", "#0b0b0f"), ("#ff4f9a", "#0b0b0f"), ("#06b6d4", "#0b0b0f")]

    for idx, (aid, display_name) in enumerate(user_list):
        plays = by_account.get(aid, [])
        stats = compute_user_stats(plays, args.year)
        if not stats:
            print(f"Skipping {display_name}: no plays in {args.year}.")
            continue
        html_doc = build_individual_html(display_name, stats, args.year, art)
        fname = f"{slug(display_name)}.html"
        fpath = os.path.join(args.out, fname)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(html_doc)
        kb = os.path.getsize(fpath) / 1024
        print(f"Wrote {fpath}  ({stats['total_secs']//60:,} min, {stats['plays']:,} plays, {kb:.0f} KB)")
        generated.append((display_name, plays, stats))
        bg, fg = palettes[idx % len(palettes)]
        index_entries.append(
            (f"{display_name}", f"{stats['total_secs']//60:,} min · Top: {stats['top_artist']}", fname, bg, fg)
        )

    # Build Together deck when exactly 2 (or 2+) users are generated
    if len(generated) >= 2:
        (n1, p1, s1), (n2, p2, s2) = generated[0], generated[1]
        tg = compute_together_stats(n1, p1, s1, n2, p2, s2, args.year)
        tg_html = build_together_html(tg, args.year, art)
        tg_path = os.path.join(args.out, "together.html")
        with open(tg_path, "w", encoding="utf-8") as f:
            f.write(tg_html)
        kb = os.path.getsize(tg_path) / 1024
        comb_mins = s1["total_secs"] // 60 + s2["total_secs"] // 60
        print(
            f"Wrote {tg_path}  ({comb_mins:,} combined min, "
            f"{tg['compat_score']}% compatibility, {kb:.0f} KB)"
        )
        index_entries.append(
            (
                f"{n1} & {n2}",
                f"{tg['compat_score']}% match · {tg['shared_artists_count']} shared artists",
                "together.html",
                "#14f195",
                "#0b0b0f",
            )
        )

    if index_entries:
        idx_path = os.path.join(args.out, "index.html")
        with open(idx_path, "w", encoding="utf-8") as f:
            f.write(build_index_html(index_entries, args.year))
        print(f"Wrote {idx_path}")

    if art.enabled:
        print(f"Artwork: {art.fetched} fetched, {art.cached} from cache, {art.failed} failed")


if __name__ == "__main__":
    main()
