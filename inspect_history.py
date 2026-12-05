#!/usr/bin/env python3
"""
inspect_history.py - Fetch, inspect, and cache Plex native music listening history
and library metadata (including synced offline Plexamp plays).

Zero external dependencies (Python 3.8+ standard library only).

Usage:
  cp .env.example .env   # fill in PLEX_URL and PLEX_TOKEN
  python3 inspect_history.py --year 2026

  # Or pass flags directly:
  python3 inspect_history.py --plex-url http://192.168.1.10:32400 --plex-token YOUR_TOKEN --year 2026
"""

import argparse
import datetime as dt
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict


def load_dotenv(path=".env"):
    """Minimal .env parser (no third-party packages required)."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


def make_ssl_context(insecure: bool):
    if not insecure:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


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
        headers = {"Accept": "application/json"}
        return http_json(url, headers=headers, ssl_ctx=self.ssl_ctx)

    def get_accounts(self):
        data = self.get("/accounts")
        accounts = data.get("MediaContainer", {}).get("Account", [])
        return {int(a["id"]): a.get("name") or f"Account {a['id']}" for a in accounts}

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
        """Fetch track metadata (duration, originalTitle, year, thumb, etc.) keyed by ratingKey."""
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
                    "duration": t.get("duration"),  # milliseconds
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
        """Fetch artist genres/styles/moods keyed by ratingKey."""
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


def local_dt(ts, tz_name=None):
    t = dt.datetime.fromtimestamp(int(ts), dt.timezone.utc)
    if tz_name:
        from zoneinfo import ZoneInfo

        return t.astimezone(ZoneInfo(tz_name))
    return t.astimezone()


def detect_sync_clusters(timestamps, window_secs=3, min_cluster=4):
    """Find clusters of plays logged within a few seconds (likely offline Plexamp syncs)."""
    if not timestamps:
        return 0, 0
    ts = sorted(timestamps)
    clusters = 0
    clustered_plays = 0
    i = 0
    while i < len(ts):
        j = i + 1
        while j < len(ts) and ts[j] - ts[j - 1] <= window_secs:
            j += 1
        size = j - i
        if size >= min_cluster:
            clusters += 1
            clustered_plays += size
        i = j
    return clusters, clustered_plays


def main():
    load_dotenv()

    p = argparse.ArgumentParser(
        description="Fetch, inspect, and cache Plex native music history and metadata."
    )
    p.add_argument("--plex-url", default=os.environ.get("PLEX_URL"))
    p.add_argument("--plex-token", default=os.environ.get("PLEX_TOKEN"))
    p.add_argument(
        "--insecure",
        action="store_true",
        default=os.environ.get("PLEX_INSECURE", "").lower() in ("1", "true", "yes"),
        help="Disable TLS certificate verification (for self-signed local certs)",
    )
    p.add_argument("--year", type=int, default=dt.date.today().year)
    p.add_argument("--tz", help="IANA timezone, e.g. America/Los_Angeles (default: local)")
    p.add_argument(
        "--out",
        default="data/plex_music_cache.json",
        help="Path to save cached Plex music history & metadata JSON",
    )
    p.add_argument(
        "--no-metadata",
        action="store_true",
        help="Skip fetching full track/artist library metadata (faster initial probe)",
    )
    args = p.parse_args()

    if not args.plex_url or not args.plex_token:
        p.error("Provide --plex-url and --plex-token (or set PLEX_URL and PLEX_TOKEN in .env)")

    plex = PlexClient(args.plex_url, args.plex_token, insecure=args.insecure)

    print(f"Connecting to Plex at {args.plex_url} ...")
    try:
        accounts = plex.get_accounts()
        music_sections = plex.get_music_sections()
    except urllib.error.URLError as exc:
        print(f"ERROR: Could not reach Plex server: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"\nAccounts ({len(accounts)}):")
    for aid, name in sorted(accounts.items()):
        print(f"  [{aid}] {name}")

    print(f"\nMusic libraries ({len(music_sections)}):")
    for sec in music_sections:
        print(f"  [section {sec['id']}] {sec['title']}")

    if not music_sections:
        print("No music libraries found on this Plex server.")
        sys.exit(1)

    all_history = []
    all_tracks = {}
    all_artists = {}

    for sec in music_sections:
        sid = sec["id"]
        print(f"\nFetching play history for '{sec['title']}' (section {sid}) ...")
        hist = plex.get_history_for_section(sid)
        track_hist = [h for h in hist if h.get("type") == "track" or h.get("grandparentTitle")]
        print(f"  Retrieved {len(track_hist):,} music history rows (total section rows: {len(hist):,})")
        all_history.extend(track_hist)

        if not args.no_metadata:
            print(f"Fetching track & artist metadata for '{sec['title']}' ...")
            sec_tracks = plex.get_section_tracks(sid)
            sec_artists = plex.get_section_artists(sid)
            all_tracks.update(sec_tracks)
            all_artists.update(sec_artists)
            print(f"  Indexed {len(sec_tracks):,} tracks and {len(sec_artists):,} artists")

    if all_history:
        sample = all_history[0]
        print(f"\nSample history item keys: {sorted(sample.keys())}")
        matched = sum(1 for h in all_history if str(h.get("ratingKey", "")) in all_tracks)
        if all_tracks:
            pct = matched / len(all_history) * 100
            print(f"Metadata match rate: {matched:,}/{len(all_history):,} ({pct:.1f}%)")

    # Group by user
    by_user = defaultdict(list)
    for h in all_history:
        aid = int(h.get("accountID", -1))
        uname = accounts.get(aid, f"Unknown ({aid})")
        by_user[(aid, uname)].append(h)

    print(f"\n=== Plex Native Music History Summary (focus year: {args.year}) ===")
    for (aid, uname), rows in sorted(by_user.items(), key=lambda kv: -len(kv[1])):
        by_year = Counter()
        year_rows = []
        for r in rows:
            va = r.get("viewedAt")
            if va is None:
                continue
            t = local_dt(va, args.tz)
            by_year[t.year] += 1
            if t.year == args.year:
                year_rows.append((t, r))

        year_str = ", ".join(f"{y}: {c:,}" for y, c in sorted(by_year.items()))
        print(f"\nUser: {uname} (accountID={aid}) — {len(rows):,} total plays")
        print(f"  By year: {year_str or 'none'}")

        if year_rows:
            ts_list = [int(r["viewedAt"]) for _, r in year_rows]
            clusters, clustered_plays = detect_sync_clusters(ts_list)
            first_t = min(t for t, _ in year_rows)
            last_t = max(t for t, _ in year_rows)
            print(
                f"  {args.year} range: {first_t:%Y-%m-%d} -> {last_t:%Y-%m-%d} "
                f"({len(year_rows):,} plays)"
            )
            if clusters:
                print(
                    f"  Sync-burst clusters detected (>=4 plays within 3s): "
                    f"{clusters} bursts ({clustered_plays:,} plays — likely offline Plexamp syncs!)"
                )

            artists = Counter()
            total_ms = 0
            for _, r in year_rows:
                rk = str(r.get("ratingKey", ""))
                meta = all_tracks.get(rk, {})
                artist = (
                    meta.get("originalTitle")
                    or r.get("originalTitle")
                    or r.get("grandparentTitle")
                    or meta.get("grandparentTitle")
                    or "Unknown"
                )
                artists[artist] += 1
                total_ms += int(meta.get("duration") or r.get("duration") or 0)

            if total_ms:
                print(f"  Est. listening time in {args.year}: {total_ms // 60000:,} min ({total_ms / 3600000:.1f} hrs)")
            top5 = ", ".join(f"{a} ({c})" for a, c in artists.most_common(5))
            print(f"  Top 5 artists ({args.year}): {top5}")

    # Save local cache
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    cache = {
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "plex_url": args.plex_url,
        "accounts": accounts,
        "music_sections": music_sections,
        "history": all_history,
        "tracks": all_tracks,
        "artists": all_artists,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    size_mb = os.path.getsize(args.out) / (1024 * 1024)
    print(f"\nSaved cache to {args.out} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()
