#!/usr/bin/env python3
"""Routes anime TV shows and movies in Sonarr & Radarr to dedicated folders, tags, and profiles.

Sonarr and Radarr Quality Profiles do not store a Root Folder path natively. This daemon
and CLI listens for Sonarr (`OnSeriesAdd`) and Radarr (`OnMovieAdded`) webhooks — and
supports one-shot `--sync` reconciliation — so any media added with an Anime profile,
tag, series type, or Japanese Anime metadata is automatically routed to the configured
anime root folder, tagged with `anime` (routing grabs to dedicated download-client
categories), and optionally upgraded from the default profile to the `Anime` profile.
"""

from __future__ import annotations

import argparse
import copy
import hmac
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


DEFAULT_SONARR_URL = "http://127.0.0.1:8989/api/v3"
DEFAULT_RADARR_URL = "http://127.0.0.1:7878/api/v3"


def log(msg: str) -> None:
    """Print a timestamped log line."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def read_api_key_from_xml(config_path: Path) -> str:
    """Read <ApiKey> from a Sonarr or Radarr config.xml file."""
    tree = ET.parse(config_path)
    key = tree.findtext("ApiKey")
    if not key or not key.strip():
        raise RuntimeError(f"ApiKey not found in {config_path}")
    return key.strip()


def resolve_api_key(
    api_key: str | None = None,
    config_xml: str | Path | None = None,
    env_key_var: str = "",
    env_xml_var: str = "",
) -> str:
    """Resolve an Arr API key from explicit value, env var, or config.xml."""
    if api_key and api_key.strip():
        return api_key.strip()
    if env_key_var:
        val = os.environ.get(env_key_var, "").strip()
        if val:
            return val
    cfg = config_xml or (os.environ.get(env_xml_var, "").strip() if env_xml_var else "")
    if cfg:
        return read_api_key_from_xml(Path(cfg))
    raise RuntimeError(
        f"No API key configured (set {env_key_var or '--api-key'} or {env_xml_var or '--config-xml'})."
    )


class ArrClient:
    """Minimal HTTP JSON client for Sonarr / Radarr v3 API."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 20) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"X-Api-Key": self.api_key}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def put(self, path: str, payload: Any) -> Any:
        return self.request("PUT", path, payload=payload)

    def post(self, path: str, payload: Any) -> Any:
        return self.request("POST", path, payload=payload)


@dataclass(frozen=True)
class ArrRoutingTarget:
    """Resolved profile IDs, tag IDs, and folder path for one Arr app."""

    root_folder: str
    anime_profile_id: int
    default_profile_id: int | None
    anime_tag_id: int
    auto_detect_japanese: bool = True


def _norm_root(path: str) -> str:
    return path.rstrip("/")


def is_japanese_anime_series(series: dict[str, Any]) -> bool:
    """Return True when series metadata clearly identifies Japanese anime."""
    lang = ((series.get("originalLanguage") or {}).get("name") or "").strip().lower()
    genres = {g.strip().lower() for g in (series.get("genres") or [])}
    return lang == "japanese" and "anime" in genres


def is_japanese_anime_movie(movie: dict[str, Any]) -> bool:
    """Return True when movie metadata clearly identifies an anime film."""
    lang = ((movie.get("originalLanguage") or {}).get("name") or "").strip().lower()
    genres = {g.strip().lower() for g in (movie.get("genres") or [])}
    return "anime" in genres or (lang == "japanese" and "animation" in genres)


def _rewrite_root_path(item: dict[str, Any], target_root: str) -> str | None:
    """Compute new full item path under target_root while preserving leaf folder."""
    current_path = (item.get("path") or "").rstrip("/")
    leaf = Path(current_path).name if current_path else ""
    if not leaf:
        title = (item.get("title") or "").strip()
        year = item.get("year")
        if not title:
            return None
        leaf = f"{title} ({year})" if year else title
    return f"{_norm_root(target_root)}/{leaf}"


def plan_series_update(
    series: dict[str, Any],
    cfg: ArrRoutingTarget,
    promote_all_in_anime_root: bool = False,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return updated Sonarr series payload and change descriptions, or (None, [])."""
    in_anime_root = _norm_root(series.get("rootFolderPath") or "") == _norm_root(cfg.root_folder)
    has_anime_profile = series.get("qualityProfileId") == cfg.anime_profile_id
    has_anime_tag = cfg.anime_tag_id in (series.get("tags") or [])
    is_anime_type = (series.get("seriesType") or "").lower() == "anime"
    detected_anime = cfg.auto_detect_japanese and is_japanese_anime_series(series)

    should_route = in_anime_root or has_anime_profile or has_anime_tag or is_anime_type or detected_anime
    if not should_route:
        return None, []

    updated = copy.deepcopy(series)
    changes: list[str] = []

    if not in_anime_root:
        new_path = _rewrite_root_path(series, cfg.root_folder)
        if new_path:
            updated["rootFolderPath"] = _norm_root(cfg.root_folder)
            updated["path"] = new_path
            changes.append(f"rootFolder->{_norm_root(cfg.root_folder)}")

    if (series.get("seriesType") or "").lower() != "anime":
        updated["seriesType"] = "anime"
        changes.append("seriesType->anime")

    tags = list(updated.get("tags") or [])
    if cfg.anime_tag_id not in tags:
        tags.append(cfg.anime_tag_id)
        updated["tags"] = sorted(set(tags))
        changes.append(f"add_tag={cfg.anime_tag_id}")

    cur_qp = series.get("qualityProfileId")
    should_promote_qp = (
        (promote_all_in_anime_root and cur_qp != cfg.anime_profile_id)
        or (
            detected_anime
            and cfg.default_profile_id is not None
            and cur_qp == cfg.default_profile_id
            and cur_qp != cfg.anime_profile_id
        )
    )
    if should_promote_qp:
        updated["qualityProfileId"] = cfg.anime_profile_id
        changes.append(f"qualityProfile->{cfg.anime_profile_id}")

    return (updated, changes) if changes else (None, [])


def plan_movie_update(
    movie: dict[str, Any],
    cfg: ArrRoutingTarget,
    promote_all_in_anime_root: bool = False,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return updated Radarr movie payload and change descriptions, or (None, [])."""
    in_anime_root = _norm_root(movie.get("rootFolderPath") or "") == _norm_root(cfg.root_folder)
    has_anime_profile = movie.get("qualityProfileId") == cfg.anime_profile_id
    has_anime_tag = cfg.anime_tag_id in (movie.get("tags") or [])
    detected_anime = cfg.auto_detect_japanese and is_japanese_anime_movie(movie)

    should_route = in_anime_root or has_anime_profile or has_anime_tag or detected_anime
    if not should_route:
        return None, []

    updated = copy.deepcopy(movie)
    changes: list[str] = []

    if not in_anime_root:
        new_path = _rewrite_root_path(movie, cfg.root_folder)
        if new_path:
            updated["rootFolderPath"] = _norm_root(cfg.root_folder)
            updated["path"] = new_path
            changes.append(f"rootFolder->{_norm_root(cfg.root_folder)}")

    tags = list(updated.get("tags") or [])
    if cfg.anime_tag_id not in tags:
        tags.append(cfg.anime_tag_id)
        updated["tags"] = sorted(set(tags))
        changes.append(f"add_tag={cfg.anime_tag_id}")

    cur_qp = movie.get("qualityProfileId")
    should_promote_qp = (
        (promote_all_in_anime_root and cur_qp != cfg.anime_profile_id)
        or (
            detected_anime
            and cfg.default_profile_id is not None
            and cur_qp == cfg.default_profile_id
            and cur_qp != cfg.anime_profile_id
        )
    )
    if should_promote_qp:
        updated["qualityProfileId"] = cfg.anime_profile_id
        changes.append(f"qualityProfile->{cfg.anime_profile_id}")

    return (updated, changes) if changes else (None, [])


def resolve_target_config(
    client: Any,
    root_folder: str,
    anime_profile_name: str,
    default_profile_name: str,
    anime_tag_label: str,
    auto_detect_japanese: bool = True,
    create_missing_tag: bool = True,
) -> ArrRoutingTarget:
    """Resolve quality profile and tag IDs from an Arr instance."""
    root_folders = client.get("/rootfolder")
    if not any(_norm_root(rf.get("path") or "") == _norm_root(root_folder) for rf in root_folders):
        raise RuntimeError(f"Root folder '{root_folder}' not found in {getattr(client, 'base_url', 'Arr')}")

    qps = client.get("/qualityprofile")
    anime_qp = next((q for q in qps if (q.get("name") or "").lower() == anime_profile_name.lower()), None)
    if not anime_qp:
        raise RuntimeError(f"Quality profile '{anime_profile_name}' not found")
    default_qp = next((q for q in qps if (q.get("name") or "").lower() == default_profile_name.lower()), None)

    tags = client.get("/tag")
    tag_obj = next((t for t in tags if (t.get("label") or "").lower() == anime_tag_label.lower()), None)
    if not tag_obj:
        if not create_missing_tag:
            raise RuntimeError(f"Tag '{anime_tag_label}' not found")
        tag_obj = client.post("/tag", {"label": anime_tag_label})

    return ArrRoutingTarget(
        root_folder=_norm_root(root_folder),
        anime_profile_id=int(anime_qp["id"]),
        default_profile_id=int(default_qp["id"]) if default_qp else None,
        anime_tag_id=int(tag_obj["id"]),
        auto_detect_japanese=auto_detect_japanese,
    )


class AnimeRouterService:
    """Stateful router handling Sonarr & Radarr single-item webhooks and full syncs."""

    def __init__(
        self,
        sonarr_client: Any | None = None,
        sonarr_target: ArrRoutingTarget | None = None,
        radarr_client: Any | None = None,
        radarr_target: ArrRoutingTarget | None = None,
        dry_run: bool = False,
        promote_all: bool = False,
    ) -> None:
        self.sonarr = sonarr_client
        self.sonarr_cfg = sonarr_target
        self.radarr = radarr_client
        self.radarr_cfg = radarr_target
        self.dry_run = dry_run
        self.promote_all = promote_all
        self._lock = threading.Lock()

    def _apply_update(
        self,
        client: Any,
        app_label: str,
        endpoint_prefix: str,
        item: dict[str, Any],
        plan_fn: Any,
        cfg: ArrRoutingTarget,
    ) -> dict[str, Any]:
        item_id = int(item["id"])
        updated, changes = plan_fn(item, cfg, promote_all_in_anime_root=self.promote_all)
        if not updated:
            return {"status": "noop", "app": app_label.lower(), "id": item_id, "title": item.get("title")}
        if self.dry_run:
            log(f"DRY-RUN {app_label} #{item_id} '{item.get('title')}': {', '.join(changes)}")
            return {"status": "dry_run", "app": app_label.lower(), "id": item_id, "changes": changes}
        move_files = any(c.startswith("rootFolder->") for c in changes)
        query = "?moveFiles=true" if move_files else ""
        client.put(f"{endpoint_prefix}/{item_id}{query}", updated)
        log(f"ROUTED {app_label} #{item_id} '{item.get('title')}': {', '.join(changes)}")
        return {"status": "updated", "app": app_label.lower(), "id": item_id, "changes": changes}

    def route_series_by_id(self, series_id: int) -> dict[str, Any]:
        if not self.sonarr or not self.sonarr_cfg:
            return {"status": "disabled", "app": "sonarr"}
        with self._lock:
            series = self.sonarr.get(f"/series/{series_id}")
            return self._apply_update(
                self.sonarr, "Sonarr", "/series", series, plan_series_update, self.sonarr_cfg
            )

    def route_movie_by_id(self, movie_id: int) -> dict[str, Any]:
        if not self.radarr or not self.radarr_cfg:
            return {"status": "disabled", "app": "radarr"}
        with self._lock:
            movie = self.radarr.get(f"/movie/{movie_id}")
            return self._apply_update(
                self.radarr, "Radarr", "/movie", movie, plan_movie_update, self.radarr_cfg
            )

    def sync_all(self) -> dict[str, int]:
        summary = {"sonarr_updated": 0, "radarr_updated": 0}
        with self._lock:
            if self.sonarr and self.sonarr_cfg:
                for s in self.sonarr.get("/series"):
                    res = self._apply_update(
                        self.sonarr, "Sonarr", "/series", s, plan_series_update, self.sonarr_cfg
                    )
                    if res["status"] in ("updated", "dry_run"):
                        summary["sonarr_updated"] += 1
            if self.radarr and self.radarr_cfg:
                for m in self.radarr.get("/movie"):
                    res = self._apply_update(
                        self.radarr, "Radarr", "/movie", m, plan_movie_update, self.radarr_cfg
                    )
                    if res["status"] in ("updated", "dry_run"):
                        summary["radarr_updated"] += 1
        return summary


def make_handler(service: AnimeRouterService, webhook_secret: str = "") -> type[BaseHTTPRequestHandler]:
    """Build HTTP request handler class bound to AnimeRouterService."""

    class WebhookHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self, parsed_query: str) -> bool:
            if not webhook_secret:
                return True
            hdr = self.headers.get("X-Webhook-Secret", "")
            if hdr and hmac.compare_digest(hdr, webhook_secret):
                return True
            params = urllib.parse.parse_qs(parsed_query)
            tok = (params.get("token") or [""])[0]
            return bool(tok and hmac.compare_digest(tok, webhook_secret))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/health":
                self._send_json(200, {"status": "ok"})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if not self._check_auth(parsed.query):
                self._send_json(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                self._send_json(400, {"error": f"invalid JSON: {exc}"})
                return

            event = (payload.get("eventType") or "").lower()
            if event == "test":
                self._send_json(200, {"status": "test_ok"})
                return

            route = parsed.path.rstrip("/")
            try:
                if route in ("/webhook/sonarr", "/sonarr"):
                    sid = (payload.get("series") or {}).get("id")
                    if not sid:
                        self._send_json(200, {"status": "ignored", "reason": "no series.id"})
                        return
                    res = service.route_series_by_id(int(sid))
                    self._send_json(200, res)
                elif route in ("/webhook/radarr", "/radarr"):
                    mid = (payload.get("movie") or {}).get("id")
                    if not mid:
                        self._send_json(200, {"status": "ignored", "reason": "no movie.id"})
                        return
                    res = service.route_movie_by_id(int(mid))
                    self._send_json(200, res)
                else:
                    self._send_json(404, {"error": "unknown webhook endpoint"})
            except Exception as exc:
                log(f"ERROR handling {route}: {exc}")
                self._send_json(500, {"error": str(exc)})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return WebhookHandler


def build_service_from_args(args: argparse.Namespace) -> AnimeRouterService:
    """Initialize Arr clients and resolved targets from CLI args & environment."""
    sonarr_client = None
    sonarr_cfg = None
    if args.sonarr_root:
        s_key = resolve_api_key(args.sonarr_api_key, args.sonarr_config_xml, "SONARR_API_KEY", "SONARR_CONFIG_XML")
        sonarr_client = ArrClient(args.sonarr_url, s_key)
        sonarr_cfg = resolve_target_config(
            sonarr_client,
            root_folder=args.sonarr_root,
            anime_profile_name=args.sonarr_anime_profile,
            default_profile_name=args.default_profile,
            anime_tag_label=args.anime_tag,
            auto_detect_japanese=not args.no_auto_detect,
        )

    radarr_client = None
    radarr_cfg = None
    if args.radarr_root:
        r_key = resolve_api_key(args.radarr_api_key, args.radarr_config_xml, "RADARR_API_KEY", "RADARR_CONFIG_XML")
        radarr_client = ArrClient(args.radarr_url, r_key)
        radarr_cfg = resolve_target_config(
            radarr_client,
            root_folder=args.radarr_root,
            anime_profile_name=args.radarr_anime_profile,
            default_profile_name=args.default_profile,
            anime_tag_label=args.anime_tag,
            auto_detect_japanese=not args.no_auto_detect,
        )

    if not sonarr_client and not radarr_client:
        raise RuntimeError("Configure at least one of --sonarr-root / SONARR_ANIME_ROOT or --radarr-root / RADARR_ANIME_ROOT.")

    return AnimeRouterService(
        sonarr_client=sonarr_client,
        sonarr_target=sonarr_cfg,
        radarr_client=radarr_client,
        radarr_target=radarr_cfg,
        dry_run=args.dry_run,
        promote_all=args.promote_existing,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Auto-route Sonarr & Radarr anime additions to dedicated root folders, tags, and profiles."
    )
    parser.add_argument("--sonarr-url", default=os.environ.get("SONARR_URL", DEFAULT_SONARR_URL))
    parser.add_argument("--sonarr-api-key", default=None)
    parser.add_argument("--sonarr-config-xml", default=None)
    parser.add_argument("--sonarr-root", default=os.environ.get("SONARR_ANIME_ROOT", ""))
    parser.add_argument("--sonarr-anime-profile", default=os.environ.get("SONARR_ANIME_PROFILE", "Anime"))

    parser.add_argument("--radarr-url", default=os.environ.get("RADARR_URL", DEFAULT_RADARR_URL))
    parser.add_argument("--radarr-api-key", default=None)
    parser.add_argument("--radarr-config-xml", default=None)
    parser.add_argument("--radarr-root", default=os.environ.get("RADARR_ANIME_ROOT", ""))
    parser.add_argument("--radarr-anime-profile", default=os.environ.get("RADARR_ANIME_PROFILE", "Anime"))

    parser.add_argument("--default-profile", default=os.environ.get("ARR_DEFAULT_PROFILE", "Any"))
    parser.add_argument("--anime-tag", default=os.environ.get("ARR_ANIME_TAG", "anime"))
    parser.add_argument("--no-auto-detect", action="store_true", help="Only route items with Anime profile, tag, or seriesType.")
    parser.add_argument("--promote-existing", action="store_true", help="Promote existing items in anime folders to the Anime profile.")
    parser.add_argument("--sync", action="store_true", help="Run one-shot reconciliation across all Sonarr/Radarr items.")
    parser.add_argument("--serve", action="store_true", help="Run HTTP webhook listener for Sonarr/Radarr OnAdded events.")
    parser.add_argument("--host", default=os.environ.get("ARR_ROUTER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ARR_ROUTER_PORT", "8991")))
    parser.add_argument("--webhook-secret", default=os.environ.get("ARR_WEBHOOK_SECRET", ""))
    parser.add_argument("--dry-run", action="store_true", help="Log planned changes without mutating Sonarr or Radarr.")
    args = parser.parse_args()

    if not args.sync and not args.serve:
        parser.error("Specify --sync, --serve, or both.")

    service = build_service_from_args(args)
    if args.sync:
        summary = service.sync_all()
        log(f"Sync complete: sonarr_updated={summary['sonarr_updated']}, radarr_updated={summary['radarr_updated']}")

    if args.serve:
        server = ThreadingHTTPServer((args.host, args.port), make_handler(service, args.webhook_secret))
        log(f"Listening on http://{args.host}:{args.port} (/webhook/sonarr, /webhook/radarr)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
