#!/usr/bin/env python3
"""Unit tests for arr_anime_router.py."""

import copy
import json
import threading
import unittest
import urllib.request

import arr_anime_router as rtr


class FakeArr:
    def __init__(self, series_list=None, movie_list=None, qps=None, tags=None, roots=None):
        self.series = {s["id"]: copy.deepcopy(s) for s in (series_list or [])}
        self.movies = {m["id"]: copy.deepcopy(m) for m in (movie_list or [])}
        self.qps = qps or [{"id": 1, "name": "Any"}, {"id": 8, "name": "Anime"}]
        self.tags = list(tags or [])
        self.roots = list(roots or [])
        self.puts = []

    def get(self, path):
        if path == "/rootfolder":
            return self.roots
        if path == "/qualityprofile":
            return self.qps
        if path == "/tag":
            return self.tags
        if path == "/series":
            return list(self.series.values())
        if path.startswith("/series/"):
            return copy.deepcopy(self.series[int(path.split("/")[-1])])
        if path == "/movie":
            return list(self.movies.values())
        if path.startswith("/movie/"):
            return copy.deepcopy(self.movies[int(path.split("/")[-1])])
        raise KeyError(path)

    def post(self, path, payload):
        if path == "/tag":
            new_id = max([t["id"] for t in self.tags], default=0) + 1
            obj = {"id": new_id, "label": payload["label"]}
            self.tags.append(obj)
            return obj
        raise KeyError(path)

    def put(self, path, payload):
        self.puts.append((path, copy.deepcopy(payload)))
        clean = path.split("?")[0]
        if clean.startswith("/series/"):
            self.series[payload["id"]] = copy.deepcopy(payload)
        elif clean.startswith("/movie/"):
            self.movies[payload["id"]] = copy.deepcopy(payload)
        return payload


class AnimeRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.s_cfg = rtr.ArrRoutingTarget(
            root_folder="/Media/shows.anime",
            anime_profile_id=8,
            default_profile_id=1,
            anime_tag_id=1,
            auto_detect_japanese=True,
        )
        self.r_cfg = rtr.ArrRoutingTarget(
            root_folder="/Media/movies.anime",
            anime_profile_id=7,
            default_profile_id=1,
            anime_tag_id=2,
            auto_detect_japanese=True,
        )

    def test_sonarr_anime_profile_redirects_from_standard_root(self) -> None:
        s = {
            "id": 10,
            "title": "Frieren",
            "rootFolderPath": "/Media/shows1",
            "path": "/Media/shows1/Frieren",
            "seriesType": "standard",
            "qualityProfileId": 8,
            "tags": [],
            "originalLanguage": {"name": "Japanese"},
            "genres": ["Anime", "Fantasy"],
        }
        updated, changes = rtr.plan_series_update(s, self.s_cfg)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["rootFolderPath"], "/Media/shows.anime")
        self.assertEqual(updated["path"], "/Media/shows.anime/Frieren")
        self.assertEqual(updated["seriesType"], "anime")
        self.assertEqual(updated["tags"], [1])
        self.assertIn("rootFolder->/Media/shows.anime", changes)

    def test_sonarr_standard_show_untouched(self) -> None:
        s = {
            "id": 11,
            "title": "The Gilded Age",
            "rootFolderPath": "/Media/shows1",
            "path": "/Media/shows1/The Gilded Age",
            "seriesType": "standard",
            "qualityProfileId": 1,
            "tags": [],
            "originalLanguage": {"name": "English"},
            "genres": ["Drama", "History"],
        }
        updated, changes = rtr.plan_series_update(s, self.s_cfg)
        self.assertIsNone(updated)
        self.assertEqual(changes, [])

    def test_radarr_anime_profile_redirects_from_movies1(self) -> None:
        m = {
            "id": 20,
            "title": "Suzume",
            "year": 2022,
            "rootFolderPath": "/Media/Movies1",
            "path": "/Media/Movies1/Suzume (2022)",
            "qualityProfileId": 7,
            "tags": [],
            "originalLanguage": {"name": "Japanese"},
            "genres": ["Animation", "Adventure"],
        }
        updated, changes = rtr.plan_movie_update(m, self.r_cfg)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["rootFolderPath"], "/Media/movies.anime")
        self.assertEqual(updated["path"], "/Media/movies.anime/Suzume (2022)")
        self.assertEqual(updated["tags"], [2])
        self.assertIn("rootFolder->/Media/movies.anime", changes)

    def test_radarr_watchlist_japanese_animation_auto_routes_and_upgrades_default_qp(self) -> None:
        m = {
            "id": 21,
            "title": "The Boy and the Heron",
            "year": 2023,
            "rootFolderPath": "/Media/Movies1",
            "path": "/Media/Movies1/The Boy and the Heron (2023)",
            "qualityProfileId": 1,
            "tags": [],
            "originalLanguage": {"name": "Japanese"},
            "genres": ["Animation", "Adventure", "Fantasy"],
        }
        updated, changes = rtr.plan_movie_update(m, self.r_cfg)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["rootFolderPath"], "/Media/movies.anime")
        self.assertEqual(updated["qualityProfileId"], 7)
        self.assertEqual(updated["tags"], [2])

    def test_radarr_live_action_japanese_film_stays_in_movies1(self) -> None:
        m = {
            "id": 22,
            "title": "Seven Samurai",
            "year": 1954,
            "rootFolderPath": "/Media/Movies1",
            "path": "/Media/Movies1/Seven Samurai (1954)",
            "qualityProfileId": 1,
            "tags": [],
            "originalLanguage": {"name": "Japanese"},
            "genres": ["Action", "Drama"],
        }
        updated, changes = rtr.plan_movie_update(m, self.r_cfg)
        self.assertIsNone(updated)

    def test_idempotent_when_already_routed(self) -> None:
        m = {
            "id": 23,
            "title": "Akira",
            "year": 1988,
            "rootFolderPath": "/Media/movies.anime",
            "path": "/Media/movies.anime/Akira (1988)",
            "qualityProfileId": 7,
            "tags": [2],
            "originalLanguage": {"name": "Japanese"},
            "genres": ["Animation", "Science Fiction"],
        }
        updated, changes = rtr.plan_movie_update(m, self.r_cfg)
        self.assertIsNone(updated)

    def test_webhook_server_routes_radarr_on_added_with_secret(self) -> None:
        m = {
            "id": 55,
            "title": "Look Back",
            "year": 2024,
            "rootFolderPath": "/Media/Movies1",
            "path": "/Media/Movies1/Look Back (2024)",
            "qualityProfileId": 7,
            "tags": [],
            "originalLanguage": {"name": "Japanese"},
            "genres": ["Animation", "Drama"],
        }
        fake_r = FakeArr(
            movie_list=[m],
            qps=[{"id": 1, "name": "Any"}, {"id": 7, "name": "Anime"}],
            tags=[{"id": 2, "label": "anime"}],
            roots=[{"path": "/Media/movies.anime"}],
        )
        svc = rtr.AnimeRouterService(radarr_client=fake_r, radarr_target=self.r_cfg)
        srv = rtr.ThreadingHTTPServer(("127.0.0.1", 0), rtr.make_handler(svc, webhook_secret="topsecret"))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # Unauthorized rejected
            req_bad = urllib.request.Request(
                f"http://127.0.0.1:{port}/webhook/radarr",
                data=json.dumps({"eventType": "MovieAdded", "movie": {"id": 55}}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # Authorized succeeds and triggers ?moveFiles=true
            req_ok = urllib.request.Request(
                f"http://127.0.0.1:{port}/webhook/radarr?token=topsecret",
                data=json.dumps({"eventType": "MovieAdded", "movie": {"id": 55}}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=5) as resp:
                body = json.loads(resp.read().decode())
            self.assertEqual(body["status"], "updated")
            self.assertEqual(len(fake_r.puts), 1)
            self.assertEqual(fake_r.puts[0][0], "/movie/55?moveFiles=true")
            self.assertEqual(fake_r.movies[55]["rootFolderPath"], "/Media/movies.anime")
            self.assertEqual(fake_r.movies[55]["tags"], [2])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
