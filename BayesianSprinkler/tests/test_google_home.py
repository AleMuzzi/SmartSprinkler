"""Google Smart Home fulfillment — SYNC/QUERY/EXECUTE + OAuth (spec §6.6).

Covers docs/smart_lighting_implementation.md §6:

- realistic Google envelopes (requestId / intent / payload.commands);
- SYNC exposes the dimmable "Sole" light with OnOff + Brightness;
- QUERY reads the server-side cache, with ``online`` following the last
  ESP poll (stale or missing poll -> online: false);
- EXECUTE OnOff / BrightnessAbsolute go through the override path with
  source "google" (POST /light mocked) and refresh the state cache;
- error mapping (deviceOffline when the ESP push fails, protocolError on
  unknown commands / bad params);
- OAuth: authorize -> token -> refresh grant against env credentials;
- ``useLocation: outdoor`` never blocks Google (spec §6.4).
"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from bayesian_sprinkler import api, database
from tests.test_api import TEST_CONFIG

CLIENT_ID = "test-google-client-id"
CLIENT_SECRET = "test-google-client-secret"


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Throwaway SQLite file so tests never touch the real sprinkler.db."""
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test.db")


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setenv("GOOGLE_HOME_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_HOME_CLIENT_SECRET", CLIENT_SECRET)
    with patch("bayesian_sprinkler.api.BackgroundScheduler"):
        with patch("bayesian_sprinkler.api.insert_record"):
            with patch("bayesian_sprinkler.api.insert_plant_telemetry"):
                app = api.create_app(TEST_CONFIG)
                api.state._esp_status = {}
                api.state._esp_status_updated_at = None
                api.state._cached_weather = {
                    "cloud_cover": "cloudy",
                    "rain_forecast": "no",
                    "temperature": None,
                    "humidity": None,
                }
                yield TestClient(app)


@pytest.fixture(autouse=True)
def push_mock(client):
    """Mock the ESP push so no test ever hits the real device URL."""
    with patch.object(api.state.esp, "post_light") as mocked:
        yield mocked


def _intent(intent: str, payload: dict | None = None) -> dict:
    return {
        "requestId": "req-123",
        "intent": intent,
        "payload": payload if payload is not None else {},
    }


def _command(command: str, params: dict) -> dict:
    return _intent(
        "action.devices.EXECUTE",
        {"commands": [{"ids": ["sole"], "execution": [{"command": command, "params": params}]}]},
    )


def _states(resp: dict) -> dict:
    return resp.json()["payload"]["commands"][0]["states"]


def _status(resp: dict) -> str:
    return resp.json()["payload"]["commands"][0]["status"]


# ── SYNC (spec §6.2) ───────────────────────────────────────────────────


class TestSync:
    def test_sync_exposes_the_dimmable_sole_light(self, client):
        resp = client.post("/api/google-home/sync", json=_intent("action.devices.SYNC"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["requestId"] == "req-123"
        assert body["payload"]["agentUserId"]
        devices = body["payload"]["devices"]
        assert len(devices) == 1
        device = devices[0]
        assert device["id"] == "sole"
        assert device["type"] == "action.devices.types.LIGHT"
        assert device["name"]["name"] == "Sole"
        assert device["traits"] == [
            "action.devices.traits.OnOff",
            "action.devices.traits.Brightness",
        ]
        # Prototype: state comes from the next QUERY (no HomeGraph yet, §6.5).
        assert device["willReportState"] is False

    def test_malformed_envelope_is_rejected(self, client):
        assert client.post("/api/google-home/sync", json={}).status_code == 400
        assert (
            client.post(
                "/api/google-home/sync", json={"requestId": "r", "intent": "action.devices.QUERY"}
            ).status_code
            == 400
        )
        assert client.post("/api/google-home/sync", json=[1, 2]).status_code == 400


# ── Fulfillment dispatcher (single Cloud fulfillment URL) ───────────────


class TestFulfillmentDispatcher:
    """Google posts SYNC/QUERY/EXECUTE to ONE fulfillment URL: the URL
    configured in the Developer Console must point at /api/google-home,
    which routes by intent to the dedicated handlers."""

    def test_sync_routes_through_the_dispatcher(self, client):
        resp = client.post("/api/google-home", json=_intent("action.devices.SYNC"))
        assert resp.status_code == 200, resp.text
        devices = resp.json()["payload"]["devices"]
        assert [d["name"]["name"] for d in devices] == ["Sole"]

    def test_query_routes_through_the_dispatcher(self, client):
        api.state._light_state_cache = {"on": True, "brightness": 40}
        resp = client.post("/api/google-home", json=_intent("action.devices.QUERY"))
        assert resp.status_code == 200, resp.text
        states = resp.json()["payload"]["commands"][0]["states"]
        assert states["on"] is True
        assert states["brightness"] == 40

    def test_execute_routes_through_the_dispatcher(self, client, push_mock):
        resp = client.post(
            "/api/google-home",
            json=_command("action.devices.commands.OnOff", {"on": True}),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["payload"]["commands"][0]["status"] == "SUCCESS"
        push_mock.assert_called()

    def test_unknown_intent_is_400(self, client):
        resp = client.post("/api/google-home", json=_intent("action.devices.FOO"))
        assert resp.status_code == 400
        assert "Unexpected intent" in resp.json()["detail"]

    def test_malformed_envelope_is_400(self, client):
        assert client.post("/api/google-home", json={}).status_code == 400
        assert client.post("/api/google-home", json=[1, 2]).status_code == 400

    # Google's real envelope (developers.home.google.com action.devices.SYNC
    # "Request format"): intents live in an ``inputs`` array and SYNC/QUERY
    # inputs carry no ``payload`` at all.
    def test_real_google_inputs_envelope_sync(self, client):
        resp = client.post(
            "/api/google-home",
            json={
                "requestId": "ff36a3cc-ec34-11e6-b1a0-64510650abcf",
                "inputs": [{"intent": "action.devices.SYNC"}],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["requestId"] == "ff36a3cc-ec34-11e6-b1a0-64510650abcf"
        devices = resp.json()["payload"]["devices"]
        assert devices[0]["name"]["name"] == "Sole"

    def test_real_google_inputs_envelope_query(self, client):
        api.state._light_state_cache = {"on": False, "brightness": 0}
        resp = client.post(
            "/api/google-home",
            json={
                "requestId": "q-1",
                "inputs": [{"intent": "action.devices.QUERY"}],
            },
        )
        assert resp.status_code == 200, resp.text
        states = resp.json()["payload"]["commands"][0]["states"]
        assert states["on"] is False

    def test_real_google_inputs_envelope_execute(self, client, push_mock):
        resp = client.post(
            "/api/google-home",
            json={
                "requestId": "e-1",
                "inputs": [
                    {
                        "intent": "action.devices.EXECUTE",
                        "payload": {
                            "commands": [
                                {
                                    "ids": ["sole"],
                                    "execution": [
                                        {
                                            "command": "action.devices.commands.OnOff",
                                            "params": {"on": True},
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["payload"]["commands"][0]["status"] == "SUCCESS"
        push_mock.assert_called()

    def test_real_google_execute_targets_devices_not_ids(self, client, push_mock):
        """Google's EXECUTE *request* targets devices with
        ``"devices": [{"id": …}]`` (the ``ids`` array is the response
        shape); the handler must accept the documented request form."""
        resp = client.post(
            "/api/google-home",
            json={
                "requestId": "e-2",
                "inputs": [
                    {
                        "intent": "action.devices.EXECUTE",
                        "payload": {
                            "commands": [
                                {
                                    "devices": [{"id": "sole"}],
                                    "execution": [
                                        {
                                            "command": "action.devices.commands.OnOff",
                                            "params": {"on": True},
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["payload"]["commands"][0]["status"] == "SUCCESS"
        assert body["payload"]["commands"][0]["ids"] == ["sole"]
        push_mock.assert_called()

    def test_real_google_execute_brightness_via_devices(self, client, push_mock):
        resp = client.post(
            "/api/google-home",
            json={
                "requestId": "e-3",
                "inputs": [
                    {
                        "intent": "action.devices.EXECUTE",
                        "payload": {
                            "commands": [
                                {
                                    "devices": [{"id": "sole"}],
                                    "execution": [
                                        {
                                            "command": "action.devices.commands.BrightnessAbsolute",
                                            "params": {"brightness": 60},
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["payload"]["commands"][0]["states"]["brightness"] == 60

    def test_execute_without_any_device_ids_is_400(self, client):
        resp = client.post(
            "/api/google-home",
            json={
                "requestId": "e-4",
                "inputs": [
                    {
                        "intent": "action.devices.EXECUTE",
                        "payload": {
                            "commands": [
                                {
                                    "execution": [
                                        {
                                            "command": "action.devices.commands.OnOff",
                                            "params": {"on": True},
                                        }
                                    ]
                                }
                            ]
                        },
                    }
                ],
            },
        )
        assert resp.status_code == 400

    def test_per_intent_endpoints_accept_google_inputs_envelope(self, client):
        resp = client.post(
            "/api/google-home/sync",
            json={
                "requestId": "s-1",
                "inputs": [{"intent": "action.devices.SYNC"}],
            },
        )
        assert resp.status_code == 200, resp.text
        # wrong intent inside inputs is still rejected
        bad = client.post(
            "/api/google-home/sync",
            json={"requestId": "s-2", "inputs": [{"intent": "action.devices.QUERY"}]},
        )
        assert bad.status_code == 400


# ── QUERY (spec §6.2/§6.3) ─────────────────────────────────────────────


class TestQuery:
    def test_query_returns_the_cached_state(self, client):
        api.state._light_state_cache = {"on": True, "brightness": 75}
        api.state._esp_status_updated_at = datetime.utcnow()

        resp = client.post("/api/google-home/query", json=_intent("action.devices.QUERY"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["requestId"] == "req-123"
        states = _states(resp)
        assert states == {"on": True, "brightness": 75, "online": True}

    def test_query_reports_offline_when_the_last_poll_is_stale(self, client):
        api.state._light_state_cache = {"on": True, "brightness": 40}
        # TEST_CONFIG poll_interval is 120 s: anything older is stale.
        api.state._esp_status_updated_at = datetime.utcnow() - timedelta(seconds=600)

        resp = client.post("/api/google-home/query", json=_intent("action.devices.QUERY"))
        assert resp.status_code == 200
        states = _states(resp)
        assert states["online"] is False
        # The server-side state is still served (it is the last known one).
        assert states["on"] is True
        assert states["brightness"] == 40

    def test_query_is_offline_when_the_esp_never_reported(self, client):
        api.state._esp_status_updated_at = None
        resp = client.post("/api/google-home/query", json=_intent("action.devices.QUERY"))
        assert resp.status_code == 200
        assert _states(resp)["online"] is False


# ── EXECUTE (spec §6.3/§6.4) ───────────────────────────────────────────


class TestExecute:
    def test_onoff_ignites_and_pushes_to_the_esp(self, client, push_mock):
        api.state._light_state_cache = {"on": False, "brightness": 60}
        api.state._esp_status_updated_at = datetime.utcnow()

        resp = client.post(
            "/api/google-home/execute",
            json=_command("action.devices.commands.OnOff", {"on": True}),
        )
        assert resp.status_code == 200, resp.text
        assert _status(resp) == "SUCCESS"
        assert _states(resp)["on"] is True
        assert _states(resp)["brightness"] == 60  # restored from the cache

        push_mock.assert_called()
        payload = push_mock.call_args[0][0]
        assert payload["targetPercent"] == 60
        assert payload["mode"] == "manual"
        assert payload["autoEnabled"] is True
        # Cache refreshed for the next QUERY (§6.2).
        assert api.state._light_state_cache["on"] is True
        assert api.state._light_state_cache["brightness"] == 60

    def test_onoff_off_extinguishes(self, client, push_mock):
        api.state._light_state_cache = {"on": True, "brightness": 80}

        resp = client.post(
            "/api/google-home/execute",
            json=_command("action.devices.commands.OnOff", {"on": False}),
        )
        assert resp.status_code == 200
        assert _status(resp) == "SUCCESS"
        assert _states(resp)["on"] is False
        payload = push_mock.call_args[0][0]
        assert payload["mode"] == "off"
        assert payload["targetPercent"] == 0

    def test_brightness_absolute_sets_the_percent(self, client, push_mock):
        api.state._light_state_cache = {"on": False, "brightness": 0}

        resp = client.post(
            "/api/google-home/execute",
            json=_command("action.devices.commands.BrightnessAbsolute", {"brightness": 50}),
        )
        assert resp.status_code == 200, resp.text
        assert _status(resp) == "SUCCESS"
        states = _states(resp)
        assert states["on"] is True
        assert states["brightness"] == 50
        payload = push_mock.call_args[0][0]
        assert payload["targetPercent"] == 50
        assert api.state._light_state_cache == {"on": True, "brightness": 50}

    def test_esp_push_failure_maps_to_device_offline(self, client, push_mock):
        api.state._light_state_cache = {"on": False, "brightness": 30}
        push_mock.side_effect = RuntimeError("connection timeout")

        resp = client.post(
            "/api/google-home/execute",
            json=_command("action.devices.commands.OnOff", {"on": True}),
        )
        assert resp.status_code == 200
        command = resp.json()["payload"]["commands"][0]
        assert command["status"] == "ERROR"
        assert command["errorCode"] == "deviceOffline"
        assert "states" not in command
        # The server state is updated anyway and retried at the next cycle
        # (§6.5): the cache already reflects the requested state.
        assert api.state._light_state_cache["on"] is True

    @pytest.mark.parametrize(
        ("command", "params"),
        [
            ("action.devices.commands.Unsupported", {"x": 1}),
            ("action.devices.commands.BrightnessAbsolute", {"brightness": 150}),
            ("action.devices.commands.BrightnessAbsolute", {"brightness": "high"}),
            ("action.devices.commands.OnOff", {"on": "yes"}),
        ],
    )
    def test_invalid_commands_map_to_protocol_error(self, client, push_mock, command, params):
        resp = client.post("/api/google-home/execute", json=_command(command, params))
        assert resp.status_code == 200
        cmd = resp.json()["payload"]["commands"][0]
        assert cmd["status"] == "ERROR"
        assert cmd["errorCode"] == "protocolError"
        push_mock.assert_not_called()

    def test_wrong_intent_and_missing_commands_are_400(self, client):
        assert (
            client.post(
                "/api/google-home/execute",
                json=_intent("action.devices.QUERY", {"commands": []}),
            ).status_code
            == 400
        )
        assert client.post("/api/google-home/execute", json=_intent("action.devices.EXECUTE")).status_code == 400


# ── Account linking OAuth (spec §6.3 / §6.6) ───────────────────────────


class TestOAuth:
    def _authorize(self, client, redirect_uri="http://localhost:8080/cb"):
        return client.get(
            "/api/google-home/authorize",
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": redirect_uri,
                "state": "google-state",
                "scope": "",
            },
            follow_redirects=False,
        )

    def test_authorize_redirects_with_a_single_use_code(self, client):
        resp = self._authorize(client)
        assert resp.status_code == 302
        location = resp.headers["location"]
        assert location.startswith("http://localhost:8080/cb?")
        assert "code=" in location
        assert "state=google-state" in location

        code = location.split("code=")[1].split("&")[0]
        # The same code cannot be redeemed twice.
        token = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "redirect_uri": "http://localhost:8080/cb",
            },
        )
        assert token.status_code == 200, token.text
        body = token.json()
        assert body["token_type"] == "Bearer"
        assert body["expires_in"] > 0
        assert body["access_token"]
        assert body["refresh_token"]

        reuse = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert reuse.status_code == 400

    def test_refresh_grant_issues_a_new_access_token(self, client):
        first = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "authorization_code",
                "code": self._authorize(client).headers["location"].split("code=")[1].split("&")[0],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        ).json()

        refreshed = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": first["refresh_token"],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        body = refreshed.json()
        assert body["access_token"]
        assert body["access_token"] != first["access_token"]
        assert body["refresh_token"] == first["refresh_token"]

    def test_refresh_token_survives_a_redeploy(self, client):
        """The refresh token is persisted in service_config: rebuilding the
        app (redeploy) must keep Google's grant working, otherwise every
        deploy orphans it (401 on intents + invalid_grant -> offline)."""
        first = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "authorization_code",
                "code": self._authorize(client).headers["location"].split("code=")[1].split("&")[0],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        ).json()

        # Simulate a redeploy: create_app reloads state from the DB, where
        # the refresh token now lives (same pattern as the client fixture).
        with patch("bayesian_sprinkler.api.BackgroundScheduler"):
            with patch("bayesian_sprinkler.api.insert_record"):
                with patch("bayesian_sprinkler.api.insert_plant_telemetry"):
                    api.create_app(TEST_CONFIG)
        assert api.state._google_refresh == first["refresh_token"]

        refreshed = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": first["refresh_token"],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["refresh_token"] == first["refresh_token"]

    def test_bad_client_credentials_are_rejected(self, client):
        resp = self._authorize(client)
        code = resp.headers["location"].split("code=")[1].split("&")[0]
        bad = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": CLIENT_ID,
                "client_secret": "wrong-secret",
            },
        )
        assert bad.status_code == 401

    def test_authorize_rejects_unknown_client_and_response_type(self, client):
        resp = client.get(
            "/api/google-home/authorize",
            params={
                "response_type": "code",
                "client_id": "someone-else",
                "redirect_uri": "http://evil.example/cb",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400
        resp = client.get(
            "/api/google-home/authorize",
            params={"response_type": "token", "client_id": CLIENT_ID, "redirect_uri": "http://x/cb"},
            follow_redirects=False,
        )
        assert resp.status_code == 400

    def test_presented_bearer_tokens_are_validated(self, client):
        token = client.post(
            "/api/google-home/token",
            data={
                "grant_type": "authorization_code",
                "code": self._authorize(client).headers["location"].split("code=")[1].split("&")[0],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        ).json()["access_token"]

        ok = client.post(
            "/api/google-home/query",
            json=_intent("action.devices.QUERY"),
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ok.status_code == 200

        stale = client.post(
            "/api/google-home/query",
            json=_intent("action.devices.QUERY"),
            headers={"Authorization": "Bearer made-up"},
        )
        assert stale.status_code == 401


# ── Outdoor position must never block Google (spec §6.4) ───────────────


class TestOutdoorPosition:
    def test_execute_works_while_automatic_is_suppressed(self, client, push_mock):
        resp = client.post("/api/lighting/config", json={"useLocation": "outdoor"})
        assert resp.status_code == 200
        assert resp.json()["autoSuppressed"] is True

        api.state._esp_status_updated_at = datetime.utcnow()
        resp = client.post(
            "/api/google-home/execute",
            json=_command("action.devices.commands.BrightnessAbsolute", {"brightness": 45}),
        )
        assert resp.status_code == 200, resp.text
        assert _status(resp) == "SUCCESS"
        push_mock.assert_called()
        payload = push_mock.call_args[0][0]
        assert payload["targetPercent"] == 45
        assert payload["autoEnabled"] is False  # outdoor: no scheduled ignition
        assert api.state._light_state_cache == {"on": True, "brightness": 45}

    def test_query_stays_coherent_outdoors(self, client):
        client.post("/api/lighting/config", json={"useLocation": "outdoor"})
        api.state._esp_status_updated_at = datetime.utcnow()

        resp = client.post("/api/google-home/query", json=_intent("action.devices.QUERY"))
        assert resp.status_code == 200
        states = _states(resp)
        assert states["online"] is True
        # Outdoor suppression only kills the automatic side: the QUERY still
        # reports the last commanded state.
        assert states["on"] == bool(api.state._light_state_cache["on"])
