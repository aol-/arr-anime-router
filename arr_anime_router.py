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


VERSION = "1.1.0"
DEFAULT_SONARR_URL = "http://127.0.0.1:8989/api/v3"
DEFAULT_RADARR_URL = "http://127.0.0.1:7878/api/v3"


def _env_int(name: str, default: int, min_val: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= min_val else default
    except ValueError:
        return default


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
    anime_tag_label: str = "anime"
    anime_profile_name: str = "Anime"
    profile_names: tuple[tuple[int, str], ...] = ()
    tag_names: tuple[tuple[int, str], ...] = ()
    config_warnings: tuple[str, ...] = ()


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


def _path_under_root(item_path: str, root_folder: str) -> bool:
    p = _norm_root(item_path)
    r = _norm_root(root_folder)
    if not p or not r:
        return True
    return p == r or p.startswith(r + "/")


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

    cur_path = (series.get("path") or "").rstrip("/")
    path_outside_root = bool(cur_path) and not _path_under_root(cur_path, cfg.root_folder)
    if not in_anime_root or path_outside_root:
        new_path = _rewrite_root_path(series, cfg.root_folder)
        if new_path:
            updated["rootFolderPath"] = _norm_root(cfg.root_folder)
            updated["path"] = new_path
            if not in_anime_root:
                changes.append(f"rootFolder->{_norm_root(cfg.root_folder)}")
            elif path_outside_root:
                changes.append(f"path->{new_path}")

    if (series.get("seriesType") or "").lower() != "anime":
        updated["seriesType"] = "anime"
        changes.append("seriesType->anime")

    tags = list(updated.get("tags") or [])
    if cfg.anime_tag_id not in tags:
        tags.append(cfg.anime_tag_id)
        updated["tags"] = sorted(set(tags))
        tag_desc = cfg.anime_tag_label if cfg.anime_tag_id < 0 else str(cfg.anime_tag_id)
        changes.append(f"add_tag={tag_desc}")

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

    cur_path = (movie.get("path") or "").rstrip("/")
    path_outside_root = bool(cur_path) and not _path_under_root(cur_path, cfg.root_folder)
    if not in_anime_root or path_outside_root:
        new_path = _rewrite_root_path(movie, cfg.root_folder)
        if new_path:
            updated["rootFolderPath"] = _norm_root(cfg.root_folder)
            updated["path"] = new_path
            if not in_anime_root:
                changes.append(f"rootFolder->{_norm_root(cfg.root_folder)}")
            elif path_outside_root:
                changes.append(f"path->{new_path}")

    tags = list(updated.get("tags") or [])
    if cfg.anime_tag_id not in tags:
        tags.append(cfg.anime_tag_id)
        updated["tags"] = sorted(set(tags))
        tag_desc = cfg.anime_tag_label if cfg.anime_tag_id < 0 else str(cfg.anime_tag_id)
        changes.append(f"add_tag={tag_desc}")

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


def audit_item_drift(
    app_label: str,
    item: dict[str, Any],
    cfg: ArrRoutingTarget,
    *,
    is_series: bool,
    promote_all: bool = False,
) -> dict[str, Any] | None:
    """Inspect one Sonarr series or Radarr movie for root-folder, path, tag, type, or profile drift."""
    plan_fn = plan_series_update if is_series else plan_movie_update
    updated, changes = plan_fn(item, cfg, promote_all_in_anime_root=promote_all)

    cur_root = _norm_root(item.get("rootFolderPath") or "")
    cur_path = (item.get("path") or "").rstrip("/")
    target_root = _norm_root(cfg.root_folder)
    in_anime_root = cur_root == target_root

    drift_types: list[str] = []
    if any(c.startswith("rootFolder->") for c in changes):
        drift_types.append("root_folder_drift")
    if in_anime_root and cur_path and not _path_under_root(cur_path, target_root):
        drift_types.append("path_root_mismatch")
        new_p = _rewrite_root_path(item, target_root)
        if new_p and f"path->{new_p}" not in changes:
            changes = list(changes) + [f"path->{new_p}"]
    if any(c.startswith("add_tag=") for c in changes):
        drift_types.append("missing_anime_tag")
    if any(c == "seriesType->anime" for c in changes):
        drift_types.append("series_type_drift")
    if any(c.startswith("qualityProfile->") for c in changes):
        drift_types.append("profile_drift")

    if not drift_types:
        return None

    prof_map = dict(cfg.profile_names)
    tag_map = dict(cfg.tag_names)
    cur_qp_id = item.get("qualityProfileId")
    tgt_qp_id = (updated or item).get("qualityProfileId")
    cur_tag_ids = [int(t) for t in (item.get("tags") or [])]
    tgt_tag_ids = [int(t) for t in ((updated or item).get("tags") or [])]

    def _tag_lbl(tid: int) -> str:
        if tid == cfg.anime_tag_id:
            return cfg.anime_tag_label
        return tag_map.get(tid, f"#{tid}")

    target_path = (updated or {}).get("path") or (_rewrite_root_path(item, target_root) if "path_root_mismatch" in drift_types else cur_path)
    return {
        "app": app_label.lower(),
        "id": int(item["id"]),
        "title": str(item.get("title") or ""),
        "drift_types": drift_types,
        "current_root": cur_root or "-",
        "target_root": (updated or {}).get("rootFolderPath") or cur_root or target_root,
        "current_path": cur_path or "-",
        "target_path": target_path or "-",
        "current_tags": [_tag_lbl(t) for t in cur_tag_ids],
        "target_tags": [_tag_lbl(t) for t in tgt_tag_ids],
        "current_profile": prof_map.get(cur_qp_id, f"#{cur_qp_id}") if cur_qp_id is not None else "-",
        "target_profile": prof_map.get(tgt_qp_id, cfg.anime_profile_name if tgt_qp_id == cfg.anime_profile_id else f"#{tgt_qp_id}") if tgt_qp_id is not None else "-",
        "changes": list(changes),
    }


def format_audit_diff_table(report: dict[str, Any]) -> str:
    """Format a dry-run diff table of detected root-folder, tag, and profile drifts."""
    drifts: list[dict[str, Any]] = list(report.get("drifts") or [])
    lines: list[str] = [
        f"=== ARR ANIME ROUTER DRIFT AUDIT (v{report.get('version', VERSION)}) ===",
        f"Scanned: {report.get('total_scanned', 0)} item(s) "
        f"[sonarr={report.get('sonarr_scanned', 0)}, radarr={report.get('radarr_scanned', 0)}] | "
        f"Drifts: {report.get('drift_count', len(drifts))}",
    ]
    for warn in report.get("config_warnings") or []:
        lines.append(f"[warn] {warn}")
    if not drifts:
        lines.append("No root-folder, tag, seriesType, or profile drift detected.")
        return "\n".join(lines)

    headers = ("APP", "ID", "TITLE", "DRIFT", "ROOT / PATH (CUR -> TGT)", "TAGS (CUR -> TGT)", "PROFILE")
    rows: list[tuple[str, ...]] = []
    for d in drifts:
        if d["current_root"] != d["target_root"]:
            root_diff = f"{d['current_root']} -> {d['target_root']}"
        elif "path_root_mismatch" in (d.get("drift_types") or []) or d.get("current_path") != d.get("target_path"):
            root_diff = f"{d['current_path']} -> {d['target_path']}"
        else:
            root_diff = f"{d['current_root']} (ok)"
        cur_t = ",".join(d["current_tags"]) or "-"
        tgt_t = ",".join(d["target_tags"]) or "-"
        tag_diff = f"{cur_t} -> {tgt_t}" if cur_t != tgt_t else f"{cur_t} (ok)"
        prof_diff = (
            f"{d['current_profile']} -> {d['target_profile']}"
            if d["current_profile"] != d["target_profile"]
            else d["current_profile"]
        )
        rows.append(
            (
                str(d["app"]).upper(),
                str(d["id"]),
                str(d["title"])[:28],
                ",".join(d["drift_types"]),
                root_diff,
                tag_diff,
                prof_diff,
            )
        )

    widths = [
        max(len(headers[i]), max(len(r[i]) for r in rows))
        for i in range(len(headers))
    ]
    fmt = "  ".join(f"{{:{w}}}" for w in widths)
    sep = "  ".join("-" * w for w in widths)
    lines.append("")
    lines.append(fmt.format(*headers))
    lines.append(sep)
    for row in rows:
        lines.append(fmt.format(*row))
    counts = report.get("counts_by_drift_type") or {}
    if counts:
        summary_bits = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        lines.append("")
        lines.append(f"Drift Breakdown: {summary_bits}")
    return "\n".join(lines)


def resolve_target_config(
    client: Any,
    root_folder: str,
    anime_profile_name: str,
    default_profile_name: str,
    anime_tag_label: str,
    auto_detect_japanese: bool = True,
    create_missing_tag: bool = True,
    allow_missing_tag: bool = False,
) -> ArrRoutingTarget:
    """Resolve quality profile and tag IDs from an Arr instance."""
    warnings: list[str] = []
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
        if create_missing_tag and not allow_missing_tag:
            tag_obj = client.post("/tag", {"label": anime_tag_label})
            tags = list(tags) + [tag_obj]
        elif allow_missing_tag:
            tag_obj = {"id": -1, "label": anime_tag_label}
            warnings.append(f"Tag '{anime_tag_label}' does not exist yet in {getattr(client, 'base_url', 'Arr')}")
        else:
            raise RuntimeError(f"Tag '{anime_tag_label}' not found")

    prof_names = tuple((int(q["id"]), str(q.get("name") or f"#{q['id']}")) for q in qps if q.get("id") is not None)
    tag_names = tuple((int(t["id"]), str(t.get("label") or f"#{t['id']}")) for t in tags if t.get("id") is not None)

    return ArrRoutingTarget(
        root_folder=_norm_root(root_folder),
        anime_profile_id=int(anime_qp["id"]),
        default_profile_id=int(default_qp["id"]) if default_qp else None,
        anime_tag_id=int(tag_obj["id"]),
        auto_detect_japanese=auto_detect_japanese,
        anime_tag_label=anime_tag_label,
        anime_profile_name=str(anime_qp.get("name") or anime_profile_name),
        profile_names=prof_names,
        tag_names=tag_names,
        config_warnings=tuple(warnings),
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
        quiet: bool = False,
    ) -> None:
        self.sonarr = sonarr_client
        self.sonarr_cfg = sonarr_target
        self.radarr = radarr_client
        self.radarr_cfg = radarr_target
        self.dry_run = dry_run
        self.promote_all = promote_all
        self.quiet = quiet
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
            if not self.quiet:
                log(f"DRY-RUN {app_label} #{item_id} '{item.get('title')}': {', '.join(changes)}")
            return {"status": "dry_run", "app": app_label.lower(), "id": item_id, "changes": changes}
        move_files = any(c.startswith(("rootFolder->", "path->")) for c in changes)
        query = "?moveFiles=true" if move_files else ""
        client.put(f"{endpoint_prefix}/{item_id}{query}", updated)
        if not self.quiet:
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

    def audit_all(self) -> dict[str, Any]:
        """Strictly read-only root-folder, tag, seriesType, and profile drift scan."""
        drifts: list[dict[str, Any]] = []
        counts_by_type: dict[str, int] = {}
        sonarr_scanned = 0
        radarr_scanned = 0
        warnings: list[str] = []

        with self._lock:
            if self.sonarr and self.sonarr_cfg:
                warnings.extend(self.sonarr_cfg.config_warnings)
                for s in self.sonarr.get("/series"):
                    sonarr_scanned += 1
                    finding = audit_item_drift(
                        "Sonarr", s, self.sonarr_cfg, is_series=True, promote_all=self.promote_all
                    )
                    if finding:
                        drifts.append(finding)
                        for dt_name in finding["drift_types"]:
                            counts_by_type[dt_name] = counts_by_type.get(dt_name, 0) + 1
            if self.radarr and self.radarr_cfg:
                warnings.extend(self.radarr_cfg.config_warnings)
                for m in self.radarr.get("/movie"):
                    radarr_scanned += 1
                    finding = audit_item_drift(
                        "Radarr", m, self.radarr_cfg, is_series=False, promote_all=self.promote_all
                    )
                    if finding:
                        drifts.append(finding)
                        for dt_name in finding["drift_types"]:
                            counts_by_type[dt_name] = counts_by_type.get(dt_name, 0) + 1

        drifts.sort(key=lambda d: (d["app"], d["title"].lower(), d["id"]))
        return {
            "version": VERSION,
            "total_scanned": sonarr_scanned + radarr_scanned,
            "sonarr_scanned": sonarr_scanned,
            "radarr_scanned": radarr_scanned,
            "drift_count": len(drifts),
            "counts_by_drift_type": counts_by_type,
            "config_warnings": warnings,
            "drifts": drifts,
        }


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
                if length < 0 or length > 1024 * 1024:
                    self._send_json(400, {"error": "invalid Content-Length"})
                    return
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "JSON object required"})
                    return
            except Exception as exc:
                self._send_json(400, {"error": f"invalid JSON: {exc}"})
                return

            raw_event = payload.get("eventType")
            if raw_event is not None and not isinstance(raw_event, str):
                self._send_json(400, {"error": "eventType must be a string"})
                return
            event = (raw_event or "").strip().lower()
            if event == "test":
                self._send_json(200, {"status": "test_ok"})
                return

            def _parse_positive_id(raw_id: Any, field_name: str) -> int | None:
                if raw_id is None:
                    return None
                if isinstance(raw_id, bool):
                    raise ValueError(f"invalid {field_name}; expected positive integer")
                if isinstance(raw_id, int):
                    if raw_id > 0:
                        return raw_id
                    raise ValueError(f"invalid {field_name}; expected positive integer")
                if isinstance(raw_id, str):
                    s = raw_id.strip()
                    if s.isdigit() and int(s) > 0:
                        return int(s)
                raise ValueError(f"invalid {field_name}; expected positive integer")

            route = parsed.path.rstrip("/")
            try:
                if route in ("/webhook/sonarr", "/sonarr"):
                    series_obj = payload.get("series")
                    if series_obj is not None and not isinstance(series_obj, dict):
                        self._send_json(400, {"error": "series must be a JSON object"})
                        return
                    raw_sid = series_obj.get("id") if isinstance(series_obj, dict) else None
                    try:
                        sid = _parse_positive_id(raw_sid, "series.id")
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    if sid is None:
                        self._send_json(200, {"status": "ignored", "reason": "no series.id"})
                        return
                    res = service.route_series_by_id(sid)
                    self._send_json(200, res)
                elif route in ("/webhook/radarr", "/radarr"):
                    movie_obj = payload.get("movie")
                    if movie_obj is not None and not isinstance(movie_obj, dict):
                        self._send_json(400, {"error": "movie must be a JSON object"})
                        return
                    raw_mid = movie_obj.get("id") if isinstance(movie_obj, dict) else None
                    try:
                        mid = _parse_positive_id(raw_mid, "movie.id")
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    if mid is None:
                        self._send_json(200, {"status": "ignored", "reason": "no movie.id"})
                        return
                    res = service.route_movie_by_id(mid)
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
    read_only = bool(getattr(args, "audit", False) or getattr(args, "dry_run", False))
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
            create_missing_tag=not read_only,
            allow_missing_tag=read_only,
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
            create_missing_tag=not read_only,
            allow_missing_tag=read_only,
        )

    if not sonarr_client and not radarr_client:
        raise RuntimeError("Configure at least one of --sonarr-root / SONARR_ANIME_ROOT or --radarr-root / RADARR_ANIME_ROOT.")

    return AnimeRouterService(
        sonarr_client=sonarr_client,
        sonarr_target=sonarr_cfg,
        radarr_client=radarr_client,
        radarr_target=radarr_cfg,
        dry_run=bool(args.dry_run or getattr(args, "audit", False)),
        promote_all=args.promote_existing,
        quiet=bool(getattr(args, "json_output", False)),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Auto-route Sonarr & Radarr anime additions to dedicated root folders, tags, and profiles."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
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
    parser.add_argument("--audit", action="store_true", help="Run strictly read-only root-folder & tag drift audit with dry-run diff table.")
    parser.add_argument("--fail-on-drift", action="store_true", help="With --audit, exit with status 1 if any drift is detected.")
    parser.add_argument("--json", dest="json_output", action="store_true", help="Emit JSON output for --audit or --sync.")
    parser.add_argument("--sync", action="store_true", help="Run one-shot reconciliation across all Sonarr/Radarr items.")
    parser.add_argument("--serve", action="store_true", help="Run HTTP webhook listener for Sonarr/Radarr OnAdded events.")
    parser.add_argument("--host", default=os.environ.get("ARR_ROUTER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=_env_int("ARR_ROUTER_PORT", 8991, min_val=1))
    parser.add_argument("--webhook-secret", default=os.environ.get("ARR_WEBHOOK_SECRET", ""))
    parser.add_argument("--dry-run", action="store_true", help="Log planned changes without mutating Sonarr or Radarr.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.audit and not args.sync and not args.serve:
        parser.error("Specify --audit (read-only), or --sync / --serve (or both --sync and --serve).")
    if args.audit and (args.sync or args.serve):
        parser.error("--audit is strictly read-only and cannot be combined with --sync or --serve.")
    if args.serve and not (1 <= args.port <= 65535):
        parser.error(f"Invalid --port={args.port}; must be between 1 and 65535.")

    service = build_service_from_args(args)
    if args.audit:
        report = service.audit_all()
        if args.json_output:
            print(json.dumps(report, indent=2), flush=True)
        else:
            print(format_audit_diff_table(report), flush=True)
        if args.fail_on_drift and report["drift_count"] > 0:
            return 1
        return 0

    if args.sync:
        summary = service.sync_all()
        if args.json_output:
            print(json.dumps({"version": VERSION, "dry_run": bool(args.dry_run), **summary}, indent=2), flush=True)
        else:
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
