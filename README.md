# Plex Music Wrapped

A Spotify Wrapped–style yearly music recap built directly from **Plex's native play history**—so synced **offline Plexamp plays** are included, with no Tautulli, Docker, or database required.

Generates self-contained, phone-friendly swipeable HTML decks per user (with compressed album & artist artwork embedded as base64) plus a two-user **Together** deck comparing your shared music year.

## Why Plex Native History?

Real-time session monitors like Tautulli and Tracearr only log live streams and miss tracks listened to completely offline in Plexamp. Plexamp caches offline plays locally and flushes them back to your Plex Media Server upon reconnection, so querying Plex's `/status/sessions/history/all` directly captures your full listening history.

## What's Included

**Individual decks (`<user>.html`)**
- Total listening minutes, hours, plays, active days, and year-over-year change
- #1 Artist spotlight with artwork and first play of the year
- Top 5 Artists, Top 5 Albums, and Top 5 Songs (with embedded album/artist artwork)
- Top Genres & Release Decades breakdown
- Biggest single listening day & longest consecutive-day streak
- Full 24-hour listening clock and biggest day of the week
- Month-by-month and multi-year listening charts
- All-Time Hall of Fame across your full Plex history
- Listening personality & screenshot-ready summary poster

**Two-user Together deck (`together.html`)** *(generated automatically when 2+ users are selected)*
- Combined listening time & split bar
- Music compatibility score & shared genres
- Top shared artists & shared songs
- "Who pressed play first?" discovery timeline (highlighting new-this-year shared artists)
- Signature exclusive artists ("Your own corners")
- Normalized 24-hour daily rhythm comparison
- All-Time Together Hall of Fame & summary poster

## Requirements

- Python 3.8+ (standard library only — zero `pip` installs)
- Access to your Plex Media Server and its `X-Plex-Token`

## Quick Start

1. Configure your Plex connection:

```bash
cp .env.example .env
# Edit .env with PLEX_URL and PLEX_TOKEN
# Set PLEX_INSECURE=true if your server uses a self-signed HTTPS cert
```

2. Fetch and cache your Plex music history and library metadata:

```bash
python3 inspect_history.py --year 2026
```

This prints your Plex account IDs and a listening summary, and saves a local cache to `data/plex_music_cache.json`.

3. Generate the Wrapped HTML decks:

```bash
# Automatically includes all Plex users with plays in that year
python3 plex_music_wrapped.py --year 2026

# Optional: filter specific users or map Plex usernames/IDs to friendly display names
python3 plex_music_wrapped.py --year 2026 --users "1=Alice,2=Bob"
```

Output files are written to `./wrapped/`:
- `wrapped/index.html` — quick launcher linking to all decks
- `wrapped/<user>.html` — standalone individual deck per active user
- `wrapped/together.html` — standalone shared deck (generated automatically when 2+ users are active)

## Viewing & Sharing

- **On your computer:** `open wrapped/index.html`
- **On phones over home Wi-Fi:** iOS Quick Look disables JavaScript in local `.html` files, so serving the folder briefly over HTTP gives the best mobile experience:
  ```bash
  python3 -m http.server 8000 --directory wrapped
  ```
  Then open `http://<your-computer-name>.local:8000/` on your phone.

## Options

`plex_music_wrapped.py`:

| Flag | Description |
| :--- | :--- |
| `--year` | Year to recap (default: current year) |
| `--users` | Optional: comma-separated `accountID=DisplayName` or `username=DisplayName` pairs (default: all active Plex users) |
| `--exclude-artists` | Comma-separated artist names to exclude (e.g., sleep playlists) |
| `--night-cutoff` | Drop plays from this hour (`0`–`23`) until 5 AM |
| `--tz` | IANA timezone, e.g. `America/Los_Angeles` (default: local timezone) |
| `--no-artwork` | Skip fetching and embedding album/artist artwork |
| `--cache` | Path to history cache JSON (default: `data/plex_music_cache.json`) |
| `--out` | Output directory (default: `wrapped`) |

## Credits & License

Adapted from [`rugged96/plex-wrapped`](https://github.com/rugged96/plex-wrapped). Released under the [MIT License](LICENSE).
