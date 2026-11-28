"""The startup Splash step turns Splash on with a single-key config save."""

from unittest.mock import MagicMock

from api_test_support import api_mutations_permitted


def test_single_key_save_turns_splash_on(monkeypatch):
    import api_server

    api_server.app.testing = True
    client = api_server.app.test_client()
    update = MagicMock(return_value=True)
    monkeypatch.setattr(api_server, "bot", None)
    monkeypatch.setattr(api_server.cfg, "DEXIE_ONLY_BETA", False, raising=False)
    monkeypatch.setattr(api_server.cfg, "update", update)

    with api_mutations_permitted(api_server):
        response = client.post(
            "/api/config",
            json={"key": "SPLASH_ENABLED", "value": "true"},
            headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()["success"] is True
    update.assert_called_once_with("SPLASH_ENABLED", "true", source="api_settings_save")
