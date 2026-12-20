"""Profile discovery and account sync through Silo."""

import json
from unittest.mock import patch

from core.silo_api import SiloClient, SiloError
from web.services.settings_service import SettingsService


def test_silo_profile_sync_preserves_preferences_and_omits_pin_profiles(tmp_path):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "SILO_URL": "http://silo.local", "SILO_API_KEY": "key",
        "users": [{"id": "p2", "title": "Old Name", "skip_ondeck": False,
                   "skip_watchlist": True, "days_to_monitor": 25}],
    }))
    profiles = [
        {"id": "p1", "name": "Primary", "is_primary": True},
        {"id": "p2", "name": "Updated", "is_primary": False},
        {"id": "p3", "name": "Locked", "is_primary": False, "has_pin": True},
    ]
    with patch("web.services.settings_service.SETTINGS_FILE", settings_file), \
         patch.object(SiloClient, "profiles", return_value=profiles):
        service = SettingsService()
        result = service.sync_users_from_plex()

    assert result["success"]
    assert result["added_count"] == 1
    assert [user["title"] for user in result["users"]] == ["Primary", "Updated"]
    assert result["users"][1]["days_to_monitor"] == 25
    assert result["users"][1]["skip_watchlist"] is True


def test_silo_profile_sync_keeps_settings_on_failure(tmp_path):
    settings_file = tmp_path / "settings.json"
    original = '{"SILO_URL": "http://silo.local", "SILO_API_KEY": "key"}'
    settings_file.write_text(original)
    with patch("web.services.settings_service.SETTINGS_FILE", settings_file), \
         patch.object(SiloClient, "profiles", side_effect=SiloError("Silo offline")):
        result = SettingsService().sync_users_from_plex()

    assert not result["success"]
    assert result["error"] == "Silo offline"
    assert settings_file.read_text() == original
