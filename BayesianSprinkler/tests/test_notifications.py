"""Watering mode + notification centre.

Covers the ``notification`` watering mode (dry-run inference: same doses,
no ESP command) and the notification history/badge endpoints used by the
portal's bell and by the mobile app.
"""

import pytest
from datetime import timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient

from bayesian_sprinkler import api, database
from tests.test_api import TEST_CONFIG


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Throwaway SQLite file so tests never touch the real sprinkler.db."""
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test.db")
    yield


@pytest.fixture(autouse=True)
def reset_watering_mode():
    """``state`` is a module singleton — always start/end on automatic."""
    api.state._watering_mode = "automatic"
    api.state._watering_plan = {}
    yield
    api.state._watering_mode = "automatic"
    api.state._watering_plan = {}


@pytest.fixture
def client(db):
    with patch("bayesian_sprinkler.api.BackgroundScheduler"):
        with patch("bayesian_sprinkler.api.insert_record"):
            with patch("bayesian_sprinkler.api.insert_plant_telemetry"):
                app = api.create_app(TEST_CONFIG)
                yield TestClient(app)


def _dry_hot_status() -> dict:
    """Status snapshot where every plant is thirsty.

    ``_sim_hour=4`` keeps the cycle inside the default watering window so the
    result doesn't depend on the wall clock.
    """
    return {
        "air_temperature": "32.0",
        "air_humidity": "25.0",
        "soil_moisture": "10.0",
        "soil_moisture_0": "10.0",
        "soil_moisture_1": "10.0",
        "soil_moisture_2": "10.0",
        "soil_moisture_3": "10.0",
        "water_pump": "off",
        "water_low_alert": "off",
        "_sim_hour": 4,
    }


def _run_inference(client, status: dict | None = None):
    """POST /api/inference/run with mocked ESP/weather/sleep."""
    weather = {"cloud_cover": "clear", "rain_forecast": "no"}
    with patch.object(api.state.esp, "get_status", return_value=status or _dry_hot_status()):
        with patch.object(api.state.weather, "fetch", return_value=weather):
            with patch.object(api.state.esp, "start_watering") as start:
                with patch.object(api.state.esp, "stop_watering") as stop:
                    with patch("time.sleep"):
                        response = client.post("/api/inference/run")
    return response, start, stop


def _set_mode(client, mode: str, plan: dict | None = None):
    body: dict = {"mode": mode}
    if plan is not None:
        body["plan"] = plan
    return client.post("/api/service/watering-mode", json=body)


class TestWateringMode:
    def test_defaults_to_automatic(self, client):
        assert api.state._watering_mode == "automatic"
        assert database.get_service_config("watering_mode") is None

    def test_set_notification_mode_persists(self, client):
        response = _set_mode(client, "notification")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "mode": "notification",
            "previous": "automatic",
            "plan": {},
        }
        assert api.state._watering_mode == "notification"
        assert database.get_service_config("watering_mode") == "notification"

    def test_set_automatic_mode_records_previous(self, client):
        _set_mode(client, "notification")
        response = _set_mode(client, "automatic")
        assert response.json()["previous"] == "notification"
        assert database.get_service_config("watering_mode") == "automatic"

    def test_unknown_mode_is_rejected(self, client):
        response = _set_mode(client, "manual")
        assert response.status_code == 422
        assert api.state._watering_mode == "automatic"

    def test_mode_is_visible_through_service_config(self, client):
        _set_mode(client, "notification")
        config = client.get("/api/service/config").json()["config"]
        assert config["watering_mode"] == "notification"


class TestNotificationModeDryRun:
    def test_computes_doses_without_watering(self, client):
        cistern_before = api.state._cistern_level_ml
        _set_mode(client, "notification")

        response, start, stop = _run_inference(client)

        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "notification"
        # Same values the automatic mode would have dispensed: mL, above the
        # hardware pulse floor — reported, never watered.
        assert body["proposed"], "expected at least one thirsty plant"
        assert all(dose >= api._MIN_DOSE_ML for dose in body["proposed"].values())
        # Nothing was actually dispensed.
        assert body["watered"] == {}
        start.assert_not_called()
        stop.assert_not_called()
        assert api.state._cistern_level_ml == cistern_before
        assert api.state._last_watered_doses == {}

    def test_creates_one_notification_matching_the_doses(self, client):
        _set_mode(client, "notification")

        response, _, _ = _run_inference(client)
        doses = response.json()["proposed"]

        listing = client.get("/api/notifications").json()
        assert listing["unread_count"] == 1
        assert len(listing["notifications"]) == 1
        notification = listing["notifications"][0]
        assert notification["doses"] == pytest.approx(doses)
        assert notification["unread"] is True
        assert notification["source"] == "manual"
        assert notification["opened_at"] is None
        assert notification["read_at"] is None
        assert str(int(doses["habanero"])) in notification["body"]

    def test_identical_proposal_is_not_reported_twice(self, client):
        """The hourly cycle recomputes the same doses while the soil stays
        dry — a second identical title+body must be skipped, otherwise the
        phone would buzz every hour about a proposal already shown."""
        _set_mode(client, "notification")

        _run_inference(client)
        response, _, _ = _run_inference(client)

        assert response.status_code == 200
        listing = client.get("/api/notifications").json()
        assert len(listing["notifications"]) == 1
        assert listing["unread_count"] == 1

        # A genuinely different proposal (different plants or doses) is still
        # reported: only an exact title+body match is suppressed.
        new_id = api._create_watering_notification(
            {"habanero": 200.0}, "manual", TEST_CONFIG
        )
        assert new_id is not None
        listing = client.get("/api/notifications").json()
        assert len(listing["notifications"]) == 2
        assert listing["unread_count"] == 2

    def test_same_proposal_is_reported_again_on_a_new_day(self, client):
        """Dedup is scoped to the current day: yesterday's identical proposal
        is history, not a reason to stay silent today."""
        _set_mode(client, "notification")
        _run_inference(client)

        with database.get_connection() as conn:
            conn.execute(
                "UPDATE notifications SET created_at = ? "
                "WHERE id = (SELECT MIN(id) FROM notifications)",
                ((database.now_local() - timedelta(days=1)).isoformat(),),
            )
            conn.commit()

        response, _, _ = _run_inference(client)

        assert response.status_code == 200
        assert response.json()["proposed"]
        listing = client.get("/api/notifications").json()
        assert len(listing["notifications"]) == 2
        assert listing["unread_count"] == 2

    def test_automatic_mode_waters_and_notifies_nothing(self, client):
        response, start, stop = _run_inference(client)

        assert response.status_code == 200
        assert response.json()["mode"] == "automatic"
        start.assert_called()
        stop.assert_called()

        listing = client.get("/api/notifications").json()
        assert listing["notifications"] == []
        assert listing["unread_count"] == 0

    def test_automatic_mode_refills_never_notifies(self, client):
        # The low-water gate still applies in dry-run mode: a tank-empty
        # cycle proposes nothing, exactly like it wouldn't water.
        _set_mode(client, "notification")
        status = _dry_hot_status()
        status["water_low_alert"] = "on"

        response, start, _ = _run_inference(client, status)

        assert response.status_code == 200
        assert response.json()["watered"] == {}
        assert response.json()["proposed"] == {}
        start.assert_not_called()
        assert client.get("/api/notifications").json()["unread_count"] == 0


class TestCustomMode:
    """``custom``: water the plants marked automatic, notify for the rest."""

    PLAN = {
        "habanero": "automatic",
        "naga_morich": "notification",
        "carolina_reaper": "notification",
        "rosmarino": "notification",
    }

    def test_plan_is_persisted_and_expanded_to_every_plant(self, client):
        response = _set_mode(client, "custom", plan=self.PLAN)

        assert response.status_code == 200
        plan = response.json()["plan"]
        # Every configured plant has an entry; missing ones default to automatic.
        assert set(plan) == set(TEST_CONFIG["plants"])
        assert plan["habanero"] == "automatic"
        assert plan["naga_morich"] == "notification"
        assert api.state._watering_plan == plan
        stored = database.get_service_config("watering_plan")
        assert stored is not None and "naga_morich" in stored
        assert api.state._watering_mode == "custom"

    def test_unknown_plant_in_plan_is_rejected(self, client):
        response = _set_mode(client, "custom", plan={"fern": "notification"})

        assert response.status_code == 422
        assert api.state._watering_mode == "automatic"

    def test_waters_automatic_plants_and_notifies_the_rest(self, client):
        cistern_before = api.state._cistern_level_ml
        _set_mode(client, "custom", plan=self.PLAN)

        response, start, stop = _run_inference(client)
        body = response.json()

        assert body["mode"] == "custom"
        # The automatic plant is watered for real…
        assert "habanero" in body["watered"]
        assert start.call_count == len(body["watered"])
        assert stop.call_count == len(body["watered"])
        # …the notification plants are only proposed.
        assert body["proposed"]
        assert "habanero" not in body["proposed"]
        assert set(body["proposed"]) <= {"naga_morich", "carolina_reaper", "rosmarino"}
        assert api.state._last_watered_doses == {"habanero": body["watered"]["habanero"]}
        # Cistern only paid for the plants that really got water.
        assert api.state._cistern_level_ml == pytest.approx(
            cistern_before - body["watered"]["habanero"]
        )

        # A single notification carries the proposed subset only.
        listing = client.get("/api/notifications").json()
        assert listing["unread_count"] == 1
        notification = listing["notifications"][0]
        assert set(notification["doses"]) == set(body["proposed"])
        assert "habanero" not in notification["doses"]

    def test_all_automatic_plan_waters_everything_and_notifies_nothing(self, client):
        _set_mode(
            client,
            "custom",
            plan={name: "automatic" for name in TEST_CONFIG["plants"]},
        )

        response, start, _ = _run_inference(client)
        body = response.json()

        assert body["proposed"] == {}
        assert body["watered"]
        assert start.call_count == len(body["watered"])
        assert client.get("/api/notifications").json()["notifications"] == []

    def test_plan_is_kept_when_switching_mode(self, client):
        _set_mode(client, "custom", plan=self.PLAN)
        _set_mode(client, "notification")
        assert api.state._watering_plan["naga_morich"] == "notification"

        # Back to custom: the previous plan applies again without resending it.
        _set_mode(client, "custom")
        assert api.state._watering_plan["naga_morich"] == "notification"
        assert database.get_service_config("watering_mode") == "custom"


class TestNotificationCentre:
    @staticmethod
    def _seed(client, source="manual"):
        """Insert a notification straight through the DB layer."""
        return database.insert_notification(
            source=source,
            doses={"habanero": 138.0},
            title="1 pianta da innaffiare",
            body="Habanero 138 ml — totale 138 ml",
        )

    def test_listing_returns_newest_first(self, client):
        first = self._seed(client)
        second = self._seed(client, source="scheduled")

        notifications = client.get("/api/notifications").json()["notifications"]
        assert [n["id"] for n in notifications] == [second, first]
        assert notifications[0]["doses"] == {"habanero": 138.0}

    def test_open_clears_the_badge(self, client):
        notification_id = self._seed(client)
        assert client.get("/api/notifications").json()["unread_count"] == 1

        response = client.post(f"/api/notifications/{notification_id}/open")
        assert response.status_code == 200
        assert response.json()["unread_count"] == 0

        entry = client.get("/api/notifications").json()["notifications"][0]
        assert entry["unread"] is False
        assert entry["opened_at"] is not None
        assert entry["read_at"] is None

    def test_read_clears_the_badge(self, client):
        notification_id = self._seed(client)
        response = client.post(f"/api/notifications/{notification_id}/read")
        assert response.status_code == 200
        assert response.json()["unread_count"] == 0
        entry = client.get("/api/notifications").json()["notifications"][0]
        assert entry["read_at"] is not None

    def test_read_all_clears_every_badge(self, client):
        self._seed(client)
        self._seed(client, source="scheduled")
        assert client.get("/api/notifications").json()["unread_count"] == 2

        response = client.post("/api/notifications/read-all")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "updated": 2, "unread_count": 0}

    def test_open_is_idempotent(self, client):
        notification_id = self._seed(client)
        first = client.post(f"/api/notifications/{notification_id}/open").json()
        second = client.post(f"/api/notifications/{notification_id}/open").json()
        assert first["unread_count"] == second["unread_count"] == 0

    def test_unknown_notification_returns_404(self, client):
        assert client.post("/api/notifications/9999/open").status_code == 404
        assert client.post("/api/notifications/9999/read").status_code == 404

    def test_limit_is_honoured(self, client):
        for _ in range(5):
            self._seed(client)
        assert len(client.get("/api/notifications?limit=2").json()["notifications"]) == 2

    def test_rotation_keeps_history_bounded(self, client):
        for _ in range(database.MAX_NOTIFICATIONS + 5):
            self._seed(client)
        listing = client.get("/api/notifications?limit=500").json()
        assert len(listing["notifications"]) == database.MAX_NOTIFICATIONS
        assert listing["unread_count"] == database.MAX_NOTIFICATIONS
