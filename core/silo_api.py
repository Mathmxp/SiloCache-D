"""Read Silo v2 and adapt its catalog to the cache worker's media records."""

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from plexapi.exceptions import NotFound

from core.plex_api import OnDeckItem, RecentlyAddedItem, RecentlyAddedResult


class SiloError(ConnectionError):
    """Silo data is unavailable or cannot safely drive file transfers."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def path(value):
    parsed = PurePosixPath(value)
    if not parsed.is_absolute() or ".." in parsed.parts or "\x00" in value or parsed.anchor != "/":
        raise SiloError("Silo returned an invalid local media path")
    return str(parsed)


class SiloClient:
    def __init__(self, url, key, timeout=15):
        parsed = urlsplit(url.strip())
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment
                or parsed.path.rstrip("/").endswith("/api/v2")):
            raise SiloError("Enter the base HTTP(S) URL of the Silo server, without /api/v2")
        if not re.fullmatch(r"[!-~]+", key):
            raise SiloError("Enter a Silo API key")
        self.base_url = url.strip().rstrip("/") + "/api/v2"
        self.key = key
        self.timeout = timeout
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.next_request = 0

    def get(self, route, profile=None, **params):
        headers = {"Accept": "application/json", "Authorization": "Bearer " + self.key}
        if profile is not None:
            headers["X-Profile-Id"] = str(profile)
        query = "?" + urlencode(params, doseq=True) if params else ""
        request = Request(self.base_url + route + query, headers=headers)
        time.sleep(max(0, self.next_request - time.monotonic()))
        started = time.monotonic()
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                limit = int(response.headers.get("X-RateLimit-Limit", "0"))
                self.next_request = started + max(0.07, 1 / limit + 0.001 if limit > 0 else 0)
                data = json.load(response)
                if not isinstance(data, dict):
                    raise SiloError(f"Unexpected response from Silo {route}")
                return data
        except HTTPError as exc:
            raise SiloError(f"Silo {route} returned HTTP {exc.code}") from None
        except (URLError, OSError, ValueError) as exc:
            if isinstance(exc, SiloError):
                raise
            raise SiloError(f"Could not read Silo {route}") from None

    def records(self, route, profile=None, **params):
        used_cursors = set()
        while True:
            result = self.get(route, profile, **params)
            items = result.get("items")
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise SiloError(f"Invalid Silo collection at {route}")
            page = result.get("page") or {}
            cursor = page.get("next_cursor")
            if bool(page.get("has_more")) != bool(cursor) or cursor in used_cursors:
                raise SiloError(f"Incomplete Silo collection at {route}")
            yield from items
            if not cursor:
                return
            used_cursors.add(cursor)
            params["cursor"] = cursor

    def libraries(self):
        types = {"movies": "movie", "series": "show", "mixed": "mixed"}
        libraries = {}
        for row in self.records("/libraries"):
            if not row["enabled"] or row["type"] not in types:
                continue
            key = int(row["id"])
            if key in libraries:
                raise SiloError("Silo returned a duplicate library ID")
            libraries[key] = SimpleNamespace(
                key=key, title=row["name"], type=types[row["type"]],
                locations=[path(location) for location in row["paths"]],
            )
        return libraries

    def profiles(self):
        return list(self.records("/profiles"))

    def check_access(self):
        caps = self.get("/admin/catalog/capabilities")
        self.batch_size = min(200, int(caps["item_listing_max_content_ids"]))
        if not caps["item_listing"] or not caps["item_file_paths"] or self.batch_size < 1:
            raise SiloError("Silo catalog listing and file path access are required")

    def sessions(self):
        data = self.get("/admin/sessions/summary", limit=1)
        count = data.get("count")
        if type(count) is not int or count < 0 or not isinstance(data.get("items"), list):
            raise SiloError("Could not verify Silo playback")
        if len(data["items"]) != min(count, 1):
            raise SiloError("Incomplete Silo playback summary")
        return count

    def catalog(self, **params):
        return self.records("/admin/catalog/items", include_file_paths="true", limit=200, **params)

    def lookup(self, ids, *, require_all=True):
        if not hasattr(self, "batch_size"):
            self.check_access()
        requested = list(dict.fromkeys(ids))
        rows = {}
        for start in range(0, len(requested), self.batch_size):
            batch = set(requested[start:start + self.batch_size])
            for row in self.catalog(content_ids=sorted(batch)):
                key = row["content_id"]
                if key not in batch or key in rows:
                    raise SiloError("Unexpected Silo catalog item")
                rows[key] = row
        if require_all and rows.keys() != set(requested):
            raise SiloError("Silo catalog changed while resolving files. Retry the run.")
        return rows


class SiloManager:
    """Supply Silo data through the worker's existing media source interface."""

    def __init__(self, url, key, valid_sections=(), timeout=15):
        self.client = SiloClient(url, key, timeout)
        self.valid_sections = valid_sections
        self.plex = self  # Existing pin and duplicate views use the server object.
        self.library = self
        self.profiles = []
        self.libraries = {}

    def connect(self):
        self.watchlist_complete = True
        self.client.check_access()
        self.libraries = self.client.libraries()
        self.profiles = self.client.profiles()
        primary = [profile for profile in self.profiles if profile["is_primary"]]
        if len(primary) != 1 or primary[0].get("has_pin"):
            raise SiloError("A primary Silo profile accessible to this API key is required")
        self.primary = primary[0]

    def duplicate_sections(self):
        for section in self.sections():
            if section.key not in self._library_ids(self.valid_sections):
                continue
            kinds = ("movie", "show") if section.type == "mixed" else (section.type,)
            for kind in kinds:
                yield SimpleNamespace(
                    title=section.title, type=kind,
                    all=lambda key=section.key, kind=kind: self._section_items(key, kind),
                )

    def _section_items(self, library_id, kind):
        catalog_type = "series" if kind == "show" else kind
        return [self._item(row, {library_id})
                for row in self.client.catalog(library_id=library_id, type=catalog_type)]

    def sections(self):
        return list(self.libraries.values())

    def load_user_tokens(self, *, settings_users, **_):
        self.enabled_profiles = {str(user["id"]) for user in settings_users if user.get("id") is not None}
        known_ids = {str(profile["id"]) for profile in self.profiles}
        if self.enabled_profiles - known_ids:
            raise SiloError("A configured Silo profile is missing. Update the profile list in Settings.")

    def get_newly_discovered_users(self):
        return []

    def selected_profiles(self, users_toggle, skipped):
        enabled = getattr(self, "enabled_profiles", set())
        for profile in self.profiles:
            if (profile["is_primary"] or (users_toggle and str(profile["id"]) in enabled)) and profile["name"] not in skipped:
                if profile.get("has_pin"):
                    raise SiloError("A selected Silo profile requires PIN verification")
                yield profile

    def get_active_sessions(self):
        return self.client.sessions()

    def playing_paths(self, expected_count):
        """Resolve the actual playback files without using client or device details."""
        sessions = list(self.client.records("/admin/sessions"))
        if len(sessions) != expected_count:
            raise SiloError("Silo playback changed while checking active files. Retry the run.")
        if any(not session.get("media_type") for session in sessions):
            raise SiloError("Silo did not identify an active media type. The cache run was held.")
        videos = [session for session in sessions if session["media_type"] in ("movie", "episode")]
        if any(not video.get("media_item_id") or not video.get("media_file_id") for video in videos):
            raise SiloError("Silo could not identify the active video file. The cache run was held.")
        catalog = self.client.lookup(video["media_item_id"] for video in videos)
        result = set()
        for video in videos:
            row = catalog[video["media_item_id"]]
            file_ids = {video["media_file_id"], video.get("requested_media_file_id")} - {None, "", "0"}
            if not any(version["file_id"] == video["media_file_id"] for version in row["versions"]):
                raise SiloError("Silo could not resolve the active video file. The cache run was held.")
            result.update(version["file_path"] for version in self._versions(row, set(self.libraries), file_ids))
        return result

    def is_ondeck_data_complete(self):
        return True  # A failed read raises before the worker can reach the restore phase.

    def is_watchlist_data_complete(self):
        return self.watchlist_complete

    def _library_ids(self, sections, profile=None):
        configured = {int(key) for key in sections} if sections else set(self.libraries)
        if configured - self.libraries.keys():
            raise SiloError("A configured Silo library is missing. Check the Libraries settings.")
        if profile is not None:
            visible = {int(row["id"]) for row in self.client.records("/user/libraries", profile, include_hidden="true")}
            configured &= visible
        return configured

    def _versions(self, row, library_ids, allowed_files=None):
        versions = []
        for version in row["versions"]:
            library_id = int(version["library_id"])
            if library_id not in library_ids or (allowed_files is not None and version["file_id"] not in allowed_files):
                continue
            file_path = path(version["file_path"])
            if not any(PurePosixPath(file_path).is_relative_to(root) and file_path != root
                       for root in self.libraries[library_id].locations):
                raise SiloError("Silo returned a media file outside its configured library roots")
            versions.append({**version, "file_path": file_path})
        return versions

    @staticmethod
    def _episode_info(row):
        if row["type"] == "episode":
            return {"show": row["series_title"], "season": row["season_number"], "episode": row["episode_number"]}
        return None

    def _episodes(self, series_id, profile=None):
        base = f"/catalog/series/{quote(series_id, safe='')}/seasons"
        seasons = list(self.client.records(base, profile))
        numbers = [int(season["season_number"]) for season in seasons]
        if len(set(numbers)) != len(numbers):
            raise SiloError("Silo returned duplicate seasons")
        rows = [episode for number in numbers
                for episode in self.client.records(f"{base}/{number}/episodes", profile)]
        return sorted(rows, key=lambda row: (row["season_number"], row["episode_number"]))

    def _home_cards(self, profile):
        sections = self.client.get("/home/layout", profile)["sections"]
        rows = {section["id"]: section["section_type"] for section in sections
                if section["section_type"] in ("continue_watching", "next_up")}
        if "continue_watching" not in rows.values():
            raise SiloError("Enable Continue Watching on the selected Silo profile")
        result = []
        for section_id, section_type in rows.items():
            row = self.client.get(f"/home/sections/{quote(section_id, safe='')}/items", profile)
            if row["id"] != section_id or row["section_type"] != section_type:
                raise SiloError("Silo Home changed during the cache run")
            cards = row["items"]
            if row["total_count"] > len(cards) or row.get("has_more"):
                cards = list(self.client.records("/catalog", profile, source="section",
                                                 scope="home", section_id=section_id, limit=200))
                if len(cards) < row["total_count"] or len(cards) >= 200:
                    raise SiloError("Silo Home did not return a complete playback list")
            if not isinstance(cards, list) or not all(isinstance(card, dict) for card in cards):
                raise SiloError("Invalid Silo Home row")
            result.extend(cards)
        return result

    def get_on_deck_media(self, valid_sections, days_to_monitor, number_episodes, users_toggle,
                          skip_ondeck, per_user_days=None, prefetch_minimum_minutes=0):
        result = []
        for profile in self.selected_profiles(users_toggle, skip_ondeck):
            profile_id, username = profile["id"], profile["name"]
            library_ids = self._library_ids(valid_sections, profile_id)
            if not library_ids:
                continue
            cards = self._home_cards(profile_id)
            seen = set()
            candidates = {}
            max_age = (per_user_days or {}).get(username, days_to_monitor)
            cutoff = datetime.now(timezone.utc) - timedelta(days=max_age)
            for card in cards:
                if card["type"] not in ("movie", "episode"):
                    continue
                updated = timestamp(card.get("progress_updated_at"))
                if max_age and updated and updated < cutoff:
                    continue
                cid = card["content_id"]
                candidates[cid] = (True, None)
                if card["type"] != "episode" or card["series_id"] in seen:
                    continue
                seen.add(card["series_id"])
                episodes = self._episodes(card["series_id"], profile_id)
                start = next((i for i, episode in enumerate(episodes)
                              if episode["content_id"] == cid), None)
                if start is None:
                    raise SiloError("Silo playback episode is missing from its series")
                current = episodes[start]
                candidates[cid] = (True, current)
                count = minutes = 0
                for episode in episodes[start + 1:]:
                    if count >= number_episodes and minutes >= prefetch_minimum_minutes:
                        break
                    if not episode.get("files"):
                        continue
                    candidates.setdefault(episode["content_id"], (False, episode))
                    count += 1
                    minutes += episode["runtime"] or (minutes / (count - 1) if count > 1 else 45)
            catalog = self.client.lookup(candidates)
            for cid, (current, episode) in candidates.items():
                row = catalog[cid]
                file_ids = ({file["file_id"] for file in episode.get("files", [])}
                            if episode is not None else None)
                versions = self._versions(row, library_ids, file_ids)
                if file_ids and not versions and {int(key) for key in row["library_ids"]} & library_ids:
                    raise SiloError("Silo episode file versions changed during planning")
                for version in versions:
                    result.append(OnDeckItem(
                        version["file_path"], username, self._episode_info(row),
                        is_current_ondeck=current, rating_key=cid, source="silo",
                    ))
            if cards != self._home_cards(profile_id):
                raise SiloError("Silo Continue Watching changed during planning. Retry the run.")
        return result

    def get_watchlist_media(self, valid_sections, watchlist_episodes, users_toggle,
                            skip_watchlist, **_):
        self.watchlist_complete = False
        result = []
        for profile in self.selected_profiles(users_toggle, skip_watchlist):
            profile_id = profile["id"]
            library_ids = self._library_ids(valid_sections, profile_id)
            if not library_ids:
                continue
            cards = list(self.client.records("/watchlist", profile_id, limit=100))
            candidates = {}
            for card in cards:
                cid = card["content_id"]
                if card["type"] == "movie":
                    ids = [cid]
                elif card["type"] == "series":
                    episodes = self._episodes(cid, profile_id)
                    ids = [ep["content_id"] for ep in episodes
                           if ep.get("files") and not (ep.get("user_data") or {}).get("played")]
                    ids = ids[:watchlist_episodes]
                else:
                    continue
                if ids:
                    entry = self.client.get(f"/watchlist/{quote(cid, safe='')}", profile_id)
                    added = timestamp(entry["added_at"])
                    for item_id in ids:
                        candidates[item_id] = added
            catalog = self.client.lookup(candidates)
            for cid, added in candidates.items():
                row = catalog[cid]
                for version in self._versions(row, library_ids):
                    result.append((version["file_path"], profile["name"], added,
                                   self._episode_info(row), cid, row["type"]))
        self.watchlist_complete = True
        return result

    def fetchItem(self, key):
        key = str(key)
        if key.startswith("season:"):
            _, number, series_id = key.split(":", 2)
            show = self.fetchItem(series_id)
            for season in show.seasons():
                if season.index == int(number):
                    return season
            raise NotFound(key)
        row = self.client.lookup([key], require_all=False).get(key)
        if row is None:
            raise NotFound(key)
        return self._item(row)

    def _item(self, row, library_ids=None):
        kind = row["type"]
        if library_ids is None:
            library_ids = self._library_ids(self.valid_sections)
        versions = self._versions(row, library_ids)
        media = [SimpleNamespace(
            videoResolution=str(v.get("resolution") or ""), bitrate=v.get("bitrate_kbps", 0),
            container=v.get("container", ""), videoCodec=v.get("codec_video", ""),
            parts=[SimpleNamespace(file=v["file_path"], size=v["file_size"])],
        ) for v in versions]
        item = SimpleNamespace(
            ratingKey=row["content_id"], type="show" if kind == "series" else kind,
            title=row["title"], year=row.get("year"), media=media,
            librarySectionTitle=next((self.libraries[int(key)].title for key in row["library_ids"]
                                      if int(key) in library_ids), ""),
            grandparentTitle=row.get("series_title"), grandparentRatingKey=row.get("series_id"),
            parentIndex=row.get("season_number"), index=row.get("episode_number"),
        )
        if kind == "series":
            item.episodes = lambda: self._item_episodes(item.ratingKey, library_ids)
            item.seasons = lambda: self._item_seasons(item)
        return item

    def _item_episodes(self, series_id, library_ids):
        rows = self._episodes(series_id)
        catalog = self.client.lookup(row["content_id"] for row in rows if row.get("files"))
        return [self._item(row, library_ids) for row in catalog.values()]

    def _item_seasons(self, show):
        grouped = {}
        for episode in show.episodes():
            grouped.setdefault(episode.parentIndex, []).append(episode)
        return [SimpleNamespace(
            ratingKey=f"season:{number}:{show.ratingKey}", type="season", index=number,
            title=f"Season {number}", parentTitle=show.title, leafCount=len(episodes),
            episodes=lambda episodes=episodes: episodes,
        ) for number, episodes in grouped.items()]

    def search(self, query, mediatype, limit=25):
        kind = "series" if mediatype == "show" else mediatype
        cards = list(self.client.records("/catalog", q=query, type=kind, limit=limit, query_limit=limit))
        rows = self.client.lookup(card["content_id"] for card in cards if card["type"] == kind)
        library_ids = self._library_ids(self.valid_sections)
        return [self._item(row, library_ids) for row in rows.values()
                if any(int(key) in library_ids for key in row["library_ids"])]

    def get_recently_added_media(self, valid_sections, days_to_monitor, max_items,
                                 version_preference="highest"):
        from core.pinned_media import select_media_version

        since = (datetime.now(timezone.utc) - timedelta(days=days_to_monitor)).isoformat()
        items, failed = [], []
        for library_id in self._library_ids(valid_sections):
            section = self.libraries[library_id]
            try:
                for row in self.client.catalog(library_id=library_id, added_after=since):
                    versions = self._versions(row, {library_id})
                    if not versions:
                        continue
                    media = [SimpleNamespace(
                        videoResolution=str(version.get("resolution") or ""),
                        parts=[SimpleNamespace(size=version["file_size"])],
                        version=version,
                    ) for version in versions]
                    chosen = select_media_version(SimpleNamespace(media=media), version_preference).version
                    items.append(RecentlyAddedItem(
                        chosen["file_path"], row["content_id"], row["title"], row["type"],
                        timestamp(row["added_at"]), section.title, library_id, chosen["file_size"],
                        self._episode_info(row), row.get("series_id", ""),
                        [{"file_path": v["file_path"], "size": v["file_size"], "label": v.get("resolution", ""),
                          "is_preferred": v is chosen} for v in versions],
                    ))
            except SiloError:
                failed.append(section.title)
        items.sort(key=lambda item: item.added_at, reverse=True)
        return RecentlyAddedResult(items[:max_items], failed)
