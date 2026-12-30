# Arr Anime Router (`v1.1.0`)

Zero-dependency Python 3 webhook daemon, drift auditor, and sync CLI that keeps Sonarr (`v4`) and Radarr (`v7`) anime libraries cleanly separated into dedicated anime root folders, tags, download categories, and uncapped English Dual-Audio quality profiles.

## Why It Exists

Natively in Sonarr and Radarr, **Quality Profiles** define resolution limits, upgrade cutoffs, and Custom Format scores—they cannot assign a Root Folder or Tag when adding a title. Meanwhile, request tools like Seerr can auto-route Sonarr anime TV shows, but Radarr lacks an automatic anime movie root-folder setting.

`arr-anime-router` solves this automatically across UI adds, Seerr requests, and Plex Watchlist Sync:

- **Read-Only Drift Audit (`--audit [--json] [--fail-on-drift]`):** Scans Sonarr and Radarr without mutating state (never creates tags or updates items) to detect `root_folder_drift`, `path_root_mismatch`, `missing_anime_tag`, `series_type_drift`, and `profile_drift`, rendering a human-readable dry-run diff table or structured JSON report.
- **Webhook & Periodic Sync (`--serve` / `--sync`):** Listens on `POST /webhook/sonarr` (`OnSeriesAdd`) and `POST /webhook/radarr` (`OnMovieAdded`), plus supports periodic `--sync` reconciliation.
- **Automatic Folder Routing:** Redirects any show or movie matching the `Anime` profile, `anime` tag, `anime` seriesType, or Japanese anime metadata (`originalLanguage=Japanese` + `Anime`/`Animation` genre) to `/Media/shows.anime` or `/Media/movies.anime` via `PUT ?moveFiles=true`.
- **Dedicated Download Client Tagging:** Ensures the configured `anime` tag is applied so tagged SABnzbd/download client entries automatically route downloads to `anime-tv` / `anime-movies` download folders.
- **Non-Destructive Profile Upgrade:** Optionally promotes default-profile (`Any`) auto-detected additions to your `Anime` quality profile while leaving non-anime libraries untouched.
- **Zero External Dependencies:** Pure Python 3.10+ standard library.

## Usage

```bash
# Read-only root-folder & tag drift audit with dry-run diff table (or --json / --fail-on-drift)
./arr_anime_router.py \
  --sonarr-config-xml /path/to/sonarr/config.xml \
  --sonarr-root /Media/shows.anime \
  --radarr-config-xml /path/to/radarr/config.xml \
  --radarr-root /Media/movies.anime \
  --audit

# Dry-run one-shot reconciliation across Sonarr & Radarr
./arr_anime_router.py \
  --sonarr-config-xml /path/to/sonarr/config.xml \
  --sonarr-root /Media/shows.anime \
  --radarr-config-xml /path/to/radarr/config.xml \
  --radarr-root /Media/movies.anime \
  --sync --dry-run

# Run webhook listener + initial sync (e.g. via systemd)
./arr_anime_router.py --sync --serve --host 0.0.0.0 --port 8991
```

## Configuration

| Flag | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--sonarr-url` | `SONARR_URL` | `http://127.0.0.1:8989/api/v3` | Sonarr v3 API URL |
| `--sonarr-api-key` / `--sonarr-config-xml` | `SONARR_API_KEY` / `SONARR_CONFIG_XML` | — | Sonarr API key or `config.xml` |
| `--sonarr-root` | `SONARR_ANIME_ROOT` | — | Target Sonarr anime root folder |
| `--sonarr-anime-profile` | `SONARR_ANIME_PROFILE` | `Anime` | Sonarr anime Quality Profile name |
| `--radarr-url` | `RADARR_URL` | `http://127.0.0.1:7878/api/v3` | Radarr v3 API URL |
| `--radarr-api-key` / `--radarr-config-xml` | `RADARR_API_KEY` / `RADARR_CONFIG_XML` | — | Radarr API key or `config.xml` |
| `--radarr-root` | `RADARR_ANIME_ROOT` | — | Target Radarr anime root folder |
| `--radarr-anime-profile` | `RADARR_ANIME_PROFILE` | `Anime` | Radarr anime Quality Profile name |
| `--anime-tag` | `ARR_ANIME_TAG` | `anime` | Tag applied for download client routing |
| `--webhook-secret` | `ARR_WEBHOOK_SECRET` | — | Optional shared token (`X-Webhook-Secret` or `?token=`) |
| `--host` / `--port` | `ARR_ROUTER_HOST` / `ARR_ROUTER_PORT` | `127.0.0.1` / `8991` | Webhook bind host and port |

See [`examples/`](./examples/) for sample systemd service, timer, and environment files.

## Testing

```bash
python3 test_arr_anime_router.py -v
```

## License

GPL-3.0-or-later (see `LICENSE`).
