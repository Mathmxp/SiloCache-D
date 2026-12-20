"""Silo v2 adapter and real worker coverage using disposable media."""

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from core.app import PlexCacheApp
from core.config import ConfigManager
from core.silo_api import SiloClient, SiloError, SiloManager


class SiloFixture:
    series = "series:example"
    episode = "episode:example:1:1"
    following = "episode:example:1:2"
    movie = "movie:example"
    episode_path = "/data/tv/Example/S01E01.mkv"
    following_path = "/data/tv/Example/S01E02.mkv"
    movie_path = "/data/movies/Example.mkv"

    def __init__(self):
        self.home = [
            {"type": "episode", "content_id": self.episode, "series_id": self.series,
             "episode_number": 1, "season_number": 1, "item_source": "in_progress",
             "progress_updated_at": datetime.now(timezone.utc).isoformat()},
        ]
        self.watchlist = []
        self.catalog = {
            self.episode: self.row(self.episode, self.episode_path, "episode", 1, 1),
            self.following: self.row(self.following, self.following_path, "episode", 1, 2),
            self.movie: self.row(self.movie, self.movie_path, "movie", 2),
        }
        self.active = False
        self.fail_watchlist = False

    def row(self, cid, file_path, kind, library_id, episode=None):
        row = {
            "content_id": cid, "type": kind, "title": "Example",
            "library_ids": [str(library_id)], "added_at": datetime.now(timezone.utc).isoformat(),
            "versions": [{"file_id": cid + ":file", "library_id": str(library_id),
                          "file_path": file_path, "file_size": 5, "resolution": "1080p"}],
        }
        if episode:
            row.update(series_id=self.series, series_title="Example", season_number=1, episode_number=episode)
        return row

    def request(self, route, profile=None, **params):
        if route == "/admin/catalog/capabilities":
            return {"item_listing": True, "item_file_paths": True, "item_listing_max_content_ids": 2}
        if route == "/admin/catalog/items":
            return {"items": [self.catalog[key] for key in params.get("content_ids", self.catalog)
                              if key in self.catalog]}
        if route == "/admin/sessions/summary":
            return {"count": int(self.active), "items": [{}] if self.active else []}
        if route == "/admin/sessions":
            return {"items": [{"media_type": "episode", "media_item_id": self.episode,
                               "media_file_id": self.episode + ":file"}] if self.active else []}
        if route == "/profiles":
            return {"items": [{"id": "p1", "name": "Primary", "is_primary": True}]}
        if route == "/libraries":
            return {"items": [
                {"id": "1", "name": "TV", "type": "series", "enabled": True, "paths": ["/data/tv"]},
                {"id": "2", "name": "Movies", "type": "movies", "enabled": True, "paths": ["/data/movies"]},
            ]}

        assert profile == "p1"
        if route == "/user/libraries":
            return {"items": [{"id": "1"}, {"id": "2"}]}
        if route == "/home/layout":
            return {"sections": [{"id": "continue", "section_type": "continue_watching"}]}
        if route == "/home/sections/continue/items":
            return {"id": "continue", "items": self.home, "section_type": "continue_watching",
                    "total_count": len(self.home), "item_limit": 10}
        if route.endswith("/seasons/1/episodes"):
            return {"items": [
                {"content_id": cid, "season_number": 1, "episode_number": episode, "runtime": 30,
                 "files": [{"file_id": cid + ":file", "file_size": 5}], "user_data": {"played": False}}
                for cid, episode in ((self.episode, 1), (self.following, 2))
            ]}
        if route.endswith("/seasons"):
            assert route == "/catalog/series/series%3Aexample/seasons"
            return {"items": [{"season_number": 1}]}
        if route == "/watchlist":
            if self.fail_watchlist:
                raise SiloError("Watchlist unavailable")
            return {"items": self.watchlist}
        if route == "/watchlist/movie%3Aexample":
            return {"item_id": self.movie, "added_at": self.catalog[self.movie]["added_at"]}
        raise AssertionError(f"Unexpected Silo request {route}")


@pytest.fixture
def silo(monkeypatch):
    fixture = SiloFixture()
    monkeypatch.setattr(SiloClient, "get", lambda self, *args, **kwargs: fixture.request(*args, **kwargs))
    return fixture


def test_ondeck_prefetch_and_opaque_ids(silo):
    manager = SiloManager("http://silo.local", "key", [1])
    manager.connect()
    rows = manager.get_on_deck_media([1], 90, 1, True, [])
    assert [row.file_path for row in rows] == [silo.episode_path, silo.following_path]
    assert [row.is_current_ondeck for row in rows] == [True, False]
    assert [row.rating_key for row in rows] == [silo.episode, silo.following]
    assert all(row.source == "silo" for row in rows)
    assert manager.fetchItem(silo.episode).media[0].parts[0].file == silo.episode_path


def test_watchlist_paths_and_timestamps(silo):
    silo.watchlist = [{"type": "movie", "content_id": silo.movie}]
    manager = SiloManager("http://silo.local", "key", [2])
    manager.connect()
    rows = manager.get_watchlist_media([2], 3, False, [])
    assert rows == [(silo.movie_path, "Primary", datetime.fromisoformat(silo.catalog[silo.movie]["added_at"]),
                     None, silo.movie, "movie")]


def test_catalog_paths_cannot_escape_a_library(silo):
    silo.catalog[silo.episode]["versions"][0]["file_path"] = "/data/tv-other/episode.mkv"
    manager = SiloManager("http://silo.local", "key", [1])
    manager.connect()
    with pytest.raises(SiloError, match="outside"):
        manager.get_on_deck_media([1], 90, 1, True, [])


def test_pagination_requires_a_fresh_cursor(monkeypatch):
    client = SiloClient("http://silo.local", "key")
    monkeypatch.setattr(client, "get", lambda *_args, **_params: {
        "items": [], "page": {"has_more": True, "next_cursor": "same"},
    })
    with pytest.raises(SiloError, match="Incomplete"):
        list(client.records("/watchlist", "p1", limit=1))


def test_cache_restore_cycle_holds_during_playback_and_api_failure(silo, tmp_path, monkeypatch):
    array = tmp_path / "array"
    cache = tmp_path / "cache"
    media = array / "Example" / "S01E01.mkv"
    cached = cache / "Example" / "S01E01.mkv"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"media")
    cache.mkdir()
    config_file = tmp_path / "plexcache_settings.json"
    config_file.write_text(json.dumps({
        "SILO_URL": "http://silo.local", "SILO_API_KEY": "key", "cache_dir": str(cache),
        "valid_sections": [1], "number_episodes": 0, "days_to_monitor": 90,
        "users_toggle": False, "watchlist_episodes": 1, "watchlist_toggle": True,
        "watched_move": True, "cache_retention_hours": 0, "create_plexcached_backups": True,
        "use_symlinks": True, "exit_if_active_session": True, "max_concurrent_moves_array": 1, "max_concurrent_moves_cache": 1,
        "path_mappings": [{"name": "TV", "plex_path": "/data/tv/", "real_path": str(array),
                           "cache_path": str(cache), "cacheable": True, "enabled": True}],
    }))
    monkeypatch.setattr(PlexCacheApp, "_is_mover_running", lambda self: False)
    monkeypatch.setattr(PlexCacheApp, "_setup_notification_handlers", lambda self: None)
    monkeypatch.setattr(PlexCacheApp, "_setup_logging", lambda self: setattr(self, "logging_manager", MagicMock()))
    original_paths = ConfigManager._load_path_config

    def load_test_paths(config):
        original_paths(config)
        config.paths.script_folder = str(tmp_path)
        config.paths.data_folder = str(tmp_path / "data")

    monkeypatch.setattr(ConfigManager, "_load_path_config", load_test_paths)

    def run():
        PlexCacheApp(str(config_file), record_activity=False).run()

    run()
    assert cached.read_bytes() == b"media"
    assert media.is_symlink()
    assert media.with_suffix(".mkv.silocached").read_bytes() == b"media"

    silo.home.clear()
    silo.active = True
    with pytest.raises(SiloError, match="playback is active"):
        run()
    assert cached.exists()

    settings = json.loads(config_file.read_text())
    settings["exit_if_active_session"] = False
    config_file.write_text(json.dumps(settings))
    run()
    assert cached.exists()

    silo.active = False
    silo.fail_watchlist = True
    with pytest.raises(SiloError, match="Watchlist unavailable"):
        run()
    assert cached.exists()

    silo.fail_watchlist = False
    run()
    assert media.read_bytes() == b"media" and not media.is_symlink()
    assert not cached.exists()
    assert not media.with_suffix(".mkv.silocached").exists()


def test_setup_and_connection_screen_use_silo_without_echoing_key(silo, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from web.routers import settings as settings_router, setup
    from web.services import settings_service

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    monkeypatch.setattr(settings_service, "WEB_PLEX_CACHE_FILE", tmp_path / "libraries.json")
    service = settings_service.SettingsService()
    monkeypatch.setattr(setup, "get_settings_service", lambda: service)
    monkeypatch.setattr(settings_router, "get_settings_service", lambda: service)
    monkeypatch.setattr(setup, "_setup_state", {})
    app = FastAPI()
    app.include_router(setup.router)
    app.include_router(settings_router.router, prefix="/settings")
    client = TestClient(app)

    assert "Connect to Silo" in client.get("/setup?step=2").text
    response = client.post("/setup/step2", data={
        "plex_url": "http://silo.local", "plex_token": "private-key-example",
    }, follow_redirects=False)
    assert response.headers["location"] == "/setup?step=3"
    libraries = client.get("/setup?step=3")
    assert libraries.status_code == 200 and "Movies" in libraries.text
    assert "private-key-example" not in libraries.text

    service.save_plex_settings({"plex_url": "http://silo.local", "plex_token": "private-key-example"})
    response = client.get("/settings/plex")
    assert "Silo API Key" in response.text and "private-key-example" not in response.text
    assert "Connected to Silo as Primary" in client.post("/settings/plex/test").text


def test_active_paths_use_the_silo_playing_version(silo):
    silo.active = True
    manager = SiloManager("http://silo.local", "key", [1])
    manager.connect()
    assert manager.playing_paths(manager.get_active_sessions()) == {silo.episode_path}


def test_silo_backup_scan_ignores_plexcache_backups(tmp_path):
    from core.file_operations import PlexcachedRestorer, is_sidecar_candidate

    legacy = tmp_path / "Previous.mkv.plexcached"
    silo = tmp_path / "Current.mkv.silocached"
    legacy.touch()
    silo.touch()

    assert PlexcachedRestorer([str(tmp_path)]).find_plexcached_files() == [str(silo)]
    assert not is_sidecar_candidate(legacy.name)
    assert not is_sidecar_candidate(silo.name)
