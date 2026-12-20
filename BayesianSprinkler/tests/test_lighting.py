"""Smart Grow Light Control — profiles, rotation, outdoor constraint, API.

Covers spec §4.8 of docs/smart_lighting_implementation.md:

- seasonal rotation edges (28/29 Feb -> 1 Mar, 31 May -> 1 Jun,
  31 Oct -> 1 Nov, OVERWINTERING year wrap) and manual-profile takeover;
- the three growth profiles (photoperiod + intensity) and the thermal
  derating hysteresis (30 / 34 / 29 °C);
- the ``useLocation: outdoor`` constraint: automatic side suppressed,
  manual overrides still accepted, no rotation rows, resync on indoor;
- REST contract: 422 on invalid payloads, persistence in service_config,
  structured status/history responses;
- ESP sync via ``POST /light`` with retry on the next cycle;
- day-scoped notification dedup on thermal protection.
"""

import json
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from bayesian_sprinkler import api, database, lighting_profiles as lp
from bayesian_sprinkler.api import _refresh_esp_status as _real_refresh
from bayesian_sprinkler.local_time import now as now_local
from tests.test_api import TEST_CONFIG

ROME = ZoneInfo("Europe/Rome")


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Throwaway SQLite file so tests never touch the real sprinkler.db."""
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test.db")


@pytest.fixture
def client(db):
    with patch("bayesian_sprinkler.api.BackgroundScheduler"):
        with patch("bayesian_sprinkler.api.insert_record"):
            with patch("bayesian_sprinkler.api.insert_plant_telemetry"):
                app = api.create_app(TEST_CONFIG)
                # Isolate from whatever a previous test left in the
                # singleton: no cached ESP status, no cached weather.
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
    """Mock the ESP push so no test ever hits the real device URL.

    Autouse: every endpoint that accepts a config/override pushes
    ``POST /light``, and a real request would be a slow network call.
    """
    with patch.object(api.state.esp, "post_light") as mocked:
        yield mocked


def _set_location(client, location: str) -> dict:
    resp = client.post("/api/lighting/config", json={"useLocation": location})
    assert resp.status_code == 200, resp.text
    return resp.json()


# ── Seasonal rotation (pure functions, spec §4.3/§4.8) ───────────────


class TestSeasonalRotation:
    @pytest.mark.parametrize(
        ("month_day", "expected"),
        [
            ("02-28", "OVERWINTERING"),
            ("02-29", "OVERWINTERING"),
            ("03-01", "ADULT_VEGETATIVE"),
            ("05-31", "ADULT_VEGETATIVE"),
            ("06-01", "FLOWERING_FRUITING"),
            ("10-31", "FLOWERING_FRUITING"),
            ("11-01", "OVERWINTERING"),
            ("01-15", "OVERWINTERING"),  # year wrap inside OVERWINTERING
        ],
    )
    def test_profile_for_date_edges(self, month_day, expected):
        assert lp.profile_for_date(month_day) == expected

    def test_next_switch_wraps_to_next_year(self):
        # After every start date -> first start of the following year.
        nxt = lp.next_switch("11-15", year=2026)
        assert (nxt.year, nxt.month, nxt.day) == (2027, 3, 1)

    def test_next_switch_within_year(self):
        nxt = lp.next_switch("01-15", year=2026)
        assert (nxt.year, nxt.month, nxt.day) == (2026, 3, 1)

    def test_auto_mode_reports_rotation_source(self, client):
        status = client.get("/api/lighting/status").json()
        assert status["profile_mode"] == "auto"
        assert status["profile_source"] == "seasonal_rotation"
        assert status["next_switch_at"]  # ISO string of the next switch

    def test_manual_mode_disables_rotation(self, client):
        resp = client.post(
            "/api/lighting/config",
            json={"profile_mode": "manual", "profile": "OVERWINTERING"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["profile"] == "OVERWINTERING"
        assert body["profile_source"] == "manual"
        status = client.get("/api/lighting/status").json()
        assert status["profile"] == "OVERWINTERING"
        assert status["next_switch_at"] is None  # no rotation when manual

    def test_rotation_writes_history_and_resyncs(self, client, push_mock):
        fixed = datetime(2026, 6, 15, 12, 0, tzinfo=ROME)
        api.state._light_last_profile = "ADULT_VEGETATIVE"
        with patch.object(api, "now_local", return_value=fixed):
            decision = api._lighting_cycle(api.state)
        assert decision is not None
        assert decision["profile"] == "FLOWERING_FRUITING"
        history = client.get("/api/lighting/history").json()["history"]
        assert any(
            row["reason"] == "rotazione: FLOWERING_FRUITING"
            for row in history
        )
        push_mock.assert_called()  # ESP resynced on profile change
        logs = client.get("/api/audit-log?category=lighting").json()
        assert any(
            "Lighting profile rotated: FLOWERING_FRUITING" in e["message"]
            for e in logs["entries"]
        )


# ── Profiles, photoperiod, derating (pure functions, §4.1) ───────────


class TestProfilesAndDerating:
    @pytest.mark.parametrize(
        ("profile", "hours", "intensity"),
        [
            ("ADULT_VEGETATIVE", 15, 80.0),
            ("FLOWERING_FRUITING", 15, 95.0),
            ("OVERWINTERING", 11, 50.0),
        ],
    )
    def test_profile_defaults(self, profile, hours, intensity):
        cfg = {"profile_mode": "manual", "profile": profile}
        midday = datetime(2026, 7, 1, 12, 0)
        decision = lp.decide(cfg, midday, 25.0, None, False)
        assert decision["profile"] == profile
        assert decision["inPhotoperiod"] is True
        assert decision["targetPercent"] == intensity
        start_h, start_m = (int(x) for x in decision["photoperiod_start"].split(":"))
        end_h, end_m = (int(x) for x in decision["photoperiod_end"].split(":"))
        window_hours = (end_h * 60 + end_m - start_h * 60 - start_m) / 60
        assert window_hours == pytest.approx(hours)

    def test_outside_photoperiod_is_off(self):
        cfg = {"profile_mode": "manual", "profile": "ADULT_VEGETATIVE"}
        night = datetime(2026, 7, 1, 2, 0)
        decision = lp.decide(cfg, night, 25.0, None, False)
        assert decision["targetPercent"] == 0.0
        assert decision["state"] == "off"
        assert decision["mode"] == "auto"

    def test_derating_throttle_is_proportional(self):
        cfg = {}
        # 31.5 °C: (34 - 31.5) / (34 - 30) = 0.625 -> 80 % * 0.625 = 50 %
        effective, thermal_state, emergency = lp.apply_derating(
            80.0, 31.5, cfg, False
        )
        assert thermal_state == "throttle"
        assert emergency is False
        assert effective == pytest.approx(50.0)

    def test_derating_boundary_30_is_normal(self):
        effective, thermal_state, _ = lp.apply_derating(80.0, 30.0, {}, False)
        assert thermal_state == "normal"
        assert effective == 80.0

    def test_emergency_above_34_and_hysteresis(self):
        # Above 34 °C -> emergency off.
        effective, thermal_state, emergency = lp.apply_derating(
            80.0, 34.5, {}, False
        )
        assert (effective, thermal_state, emergency) == (0.0, "emergency_off", True)
        # Still armed while between resume (29) and emergency (34).
        effective, thermal_state, emergency = lp.apply_derating(
            80.0, 30.0, {}, True
        )
        assert (effective, thermal_state, emergency) == (0.0, "emergency_off", True)
        # Recovery only below 29 °C.
        effective, thermal_state, emergency = lp.apply_derating(
            80.0, 29.5, {}, True
        )
        assert (effective, thermal_state, emergency) == (0.0, "emergency_off", True)
        effective, thermal_state, emergency = lp.apply_derating(
            80.0, 28.5, {}, True
        )
        assert thermal_state == "normal"
        assert emergency is False
        assert effective == 80.0

    def test_derating_applies_to_manual_commands_too(self):
        # Thermal protection wins over a panel/Google override (§4.2).
        cfg = {"profile_mode": "manual", "profile": "FLOWERING_FRUITING"}
        noon = datetime(2026, 7, 1, 12, 0)
        override = {"source": "panel", "on": True, "percent": 100.0,
                    "expires_at": None}
        decision = lp.decide(cfg, noon, 35.0, override, False)
        assert decision["state"] == "emergency_off"
        assert decision["targetPercent"] == 0.0


# ── REST contract (§4.5 / §4.8) ──────────────────────────────────────


class TestLightingApi:
    def test_status_shape(self, client):
        body = client.get("/api/lighting/status").json()
        for key in (
            "mode", "state", "decision", "profile", "profile_label",
            "profile_mode", "profile_source", "next_switch_at",
            "useLocation", "autoSuppressed", "reason", "autoEnabled",
            "photoperiod_start", "photoperiod_end", "inPhotoperiod",
            "targetPercent", "thermalState", "emergencyActive",
            "relay", "currentPercent", "pwm", "timeSynced",
            "override", "syncPending", "config",
        ):
            assert key in body, f"missing {key}"
        assert body["autoSuppressed"] is False
        assert body["reason"] is None

    @pytest.mark.parametrize(
        "payload",
        [
            {"profile": "NOT_A_PROFILE"},
            {"photoperiod_start": "25:00"},
            {"photoperiod_start": "7:5"},          # needs zero padding
            {"profile_mode": "whenever"},
            {"seasonal_windows": {"ADULT_VEGETATIVE": "13-01"}},
            {"seasonal_windows": {"UNKNOWN_PROFILE": "03-01"}},
            {"profiles": {"FLOWERING_FRUITING": {"intensity_percent": 150}}},
            {"ramp_minutes": 0},
            {},                                     # no field at all
        ],
    )
    def test_config_rejects_invalid_payloads(self, client, payload):
        assert client.post("/api/lighting/config", json=payload).status_code == 422

    @pytest.mark.parametrize(
        "payload",
        [
            {"percent": 150},        # out of range
            {"percent": 50},         # missing 'on'
            {"on": "maybe"},         # wrong type (no bool coercion)
        ],
    )
    def test_override_rejects_invalid_payloads(self, client, payload):
        assert (
            client.post("/api/lighting/override", json=payload).status_code
            == 422
        )

    def test_config_persists_in_service_config(self, client):
        resp = client.post(
            "/api/lighting/config",
            json={"profile_mode": "manual", "profile": "OVERWINTERING"},
        )
        assert resp.status_code == 200
        raw = database.get_service_config("lighting_config")
        assert raw is not None
        saved = json.loads(raw)
        assert saved["profile_mode"] == "manual"
        assert saved["profile"] == "OVERWINTERING"

        # A fresh app instance (restart) must reload the same choices.
        with patch("bayesian_sprinkler.api.BackgroundScheduler"):
            with patch("bayesian_sprinkler.api.insert_record"):
                with patch("bayesian_sprinkler.api.insert_plant_telemetry"):
                    restarted = TestClient(api.create_app(TEST_CONFIG))
                    status = restarted.get("/api/lighting/status").json()
        assert status["profile_mode"] == "manual"
        assert status["profile"] == "OVERWINTERING"
        assert status["profile_source"] == "manual"

    def test_partial_profile_patch_keeps_other_fields(self, client):
        resp = client.post(
            "/api/lighting/config",
            json={"profiles": {"FLOWERING_FRUITING": {"intensity_percent": 90}}},
        )
        assert resp.status_code == 200
        flower = resp.json()["config"]["profiles"]["FLOWERING_FRUITING"]
        assert flower["intensity_percent"] == 90
        assert flower["photoperiod_hours"] == 15  # untouched default kept

    def test_override_accepted_and_cleared(self, client):
        resp = client.post(
            "/api/lighting/override", json={"on": True, "percent": 60}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["mode"] == "manual"
        assert body["targetPercent"] == 60
        assert body["override"]["on"] is True
        assert body["override"]["source"] == "panel"

        cleared = client.post("/api/lighting/override", json={"clear": True})
        assert cleared.status_code == 200
        body = cleared.json()
        assert body["override"] is None
        assert body["mode"] == "auto"

    def test_override_expiry_returns_to_auto(self, client):
        resp = client.post(
            "/api/lighting/override", json={"on": True, "percent": 40}
        )
        assert resp.status_code == 200
        # Force the expiry instant into the past, then run one cycle.
        api.state._light_override["expires_at"] = now_local() - timedelta(seconds=1)
        assert api._lighting_cycle(api.state) is not None

        status = client.get("/api/lighting/status").json()
        assert status["override"] is None
        assert status["mode"] == "auto"
        history = client.get("/api/lighting/history").json()["history"]
        assert any("override scaduto" in row["reason"] for row in history)

    def test_history_roundtrip(self, client):
        client.post("/api/lighting/override", json={"on": True, "percent": 75})
        body = client.get("/api/lighting/history").json()
        assert body["count"] >= 1
        last = body["history"][-1]
        assert last["reason"]
        assert last["targetPercent"] in (75, 0)
        assert isinstance(last["relay"], bool)


# ── Outdoor constraint (spec §4.2 / §4.8) ────────────────────────────


class TestOutdoorConstraint:
    def test_outdoor_suppresses_automatic(self, client, push_mock):
        body = _set_location(client, "outdoor")
        assert body["autoSuppressed"] is True
        assert body["reason"] == "useLocation: outdoor"
        assert body["autoEnabled"] is False

        status = client.get("/api/lighting/status").json()
        assert status["autoSuppressed"] is True
        assert status["reason"] == "useLocation: outdoor"
        assert status["targetPercent"] == 0.0  # no automatic ignition
        # ESP resynced with autoEnabled=false.
        assert push_mock.call_args.args[0]["autoEnabled"] is False

    def test_outdoor_writes_no_rotation_row(self, client):
        _set_location(client, "outdoor")
        fixed = datetime(2026, 6, 15, 12, 0, tzinfo=ROME)
        api.state._light_last_profile = "ADULT_VEGETATIVE"
        with patch.object(api, "now_local", return_value=fixed):
            assert api._lighting_cycle(api.state) is not None
        history = client.get("/api/lighting/history").json()["history"]
        assert not any(
            row["reason"].startswith("rotazione:") for row in history
        )

    def test_outdoor_manual_override_still_works(self, client):
        _set_location(client, "outdoor")
        resp = client.post(
            "/api/lighting/override", json={"on": True, "percent": 55}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["autoSuppressed"] is True      # position unchanged…
        assert body["mode"] == "manual"            # …but manual accepted
        assert body["targetPercent"] == 55

        # Expiry/clear returns to *suspended* automatic, not to ignition.
        cleared = client.post("/api/lighting/override", json={"clear": True})
        body = cleared.json()
        assert body["mode"] == "auto"
        assert body["state"] == "suspended"
        assert body["targetPercent"] == 0.0

    def test_back_to_indoor_resumes_rotation_and_resyncs(self, client, push_mock):
        _set_location(client, "outdoor")
        push_mock.reset_mock()
        body = _set_location(client, "indoor")
        assert body["autoSuppressed"] is False
        assert body["profile_source"] == "seasonal_rotation"
        assert push_mock.call_count >= 1
        assert push_mock.call_args.args[0]["autoEnabled"] is True
        status = client.get("/api/lighting/status").json()
        assert status["reason"] is None

    def test_outdoor_position_change_is_audited(self, client):
        _set_location(client, "outdoor")
        logs = client.get("/api/audit-log?category=lighting").json()
        messages = [e["message"] for e in logs["entries"]]
        assert "Lighting position changed" in messages
        assert "Lighting config updated" in messages


# ── ESP sync + retries (spec §4.6 / §4.8) ────────────────────────────


class TestEspSync:
    def test_failed_push_is_flagged_and_retried(self, client, push_mock):
        push_mock.side_effect = RuntimeError("ESP unreachable")
        resp = client.post(
            "/api/lighting/config", json={"profile_mode": "manual"}
        )
        assert resp.status_code == 200
        assert resp.json()["syncPending"] is True
        assert client.get("/api/lighting/status").json()["syncPending"] is True

        # Next cycle: the ESP is back -> payload re-sent, flag cleared.
        push_mock.side_effect = None
        push_mock.reset_mock()
        assert api._lighting_cycle(api.state) is not None
        assert push_mock.call_count >= 1
        assert client.get("/api/lighting/status").json()["syncPending"] is False

    def test_state_survives_a_failed_push(self, client, push_mock):
        push_mock.side_effect = RuntimeError("ESP unreachable")
        client.post("/api/lighting/config", json={"profile_mode": "manual"})
        # The server kept the config even though the ESP never got it.
        status = client.get("/api/lighting/status").json()
        assert status["profile_mode"] == "manual"
        assert status["profile_source"] == "manual"

    def test_push_payload_matches_contract(self, client, push_mock):
        client.post("/api/lighting/override", json={"on": True, "percent": 42})
        payload = push_mock.call_args.args[0]
        assert set(payload) == {
            "mode", "autoEnabled", "targetPercent",
            "photoperiodStart", "photoperiodEnd", "rampMinutes",
        }
        assert payload["mode"] == "manual"
        assert payload["targetPercent"] == 42
        assert payload["autoEnabled"] is True
        assert ":" in payload["photoperiodStart"]
        # Manual overrides travel without the photoperiod ramp (§3.3): with
        # the default 20-minute ramp a "spento" tap would take 20 minutes
        # to open the relay. The firmware resolves rampMinutes: 0 as "jump
        # now" (500 ms settle + 120 s anti-chattering still apply).
        assert payload["rampMinutes"] == 0

    def test_cycle_resyncs_when_esp_reports_the_boot_failsafe(
        self, client, push_mock
    ):
        """The firmware boots into ``mode: off`` / ``autoEnabled: false``
        and only ``POST /light`` takes it out. After a reboot our payload
        is byte-identical, so ``payload_changed`` never fires: a fresh
        diverging report must force the resync or the light stays dark
        forever while the backend reports it on (spec §4.6)."""
        client.post("/api/lighting/override", json={"on": True, "percent": 42})
        push_mock.reset_mock()
        api.state._esp_status = {"light": {"mode": "off", "autoEnabled": False}}
        api.state._esp_status_updated_at = datetime.utcnow()
        api.state._light_sync_pending = False
        assert api.state._light_last_push is not None  # payload unchanged below

        with patch.object(api.state.esp, "get_status") as get_status:
            get_status.return_value = {
                "light": {"mode": "manual", "autoEnabled": True}
            }
            assert api._lighting_cycle(api.state) is not None
        push_mock.assert_called()
        assert api.state._light_sync_pending is False

    def test_cycle_does_not_push_when_the_esp_config_matches(
        self, client, push_mock
    ):
        client.post("/api/lighting/override", json={"on": True, "percent": 42})
        push_mock.reset_mock()
        last = api.state._light_last_push
        api.state._esp_status = {
            "light": {"mode": last["mode"], "autoEnabled": last["autoEnabled"]}
        }
        api.state._esp_status_updated_at = datetime.utcnow()
        api.state._light_sync_pending = False

        with patch.object(api.state.esp, "get_status") as get_status:
            assert api._lighting_cycle(api.state) is not None
        push_mock.assert_not_called()
        get_status.assert_not_called()  # fresh snapshot: no extra polling

    def test_cycle_ignores_a_stale_esp_snapshot(self, client, push_mock):
        """A stale report means the ESP is unreachable — there is nothing
        to reconcile against and the push would fail anyway, so the
        regular sync_pending retry owns that case."""
        client.post("/api/lighting/override", json={"on": True, "percent": 42})
        push_mock.reset_mock()
        api.state._esp_status = {"light": {"mode": "off", "autoEnabled": False}}
        api.state._esp_status_updated_at = datetime.utcnow() - timedelta(seconds=600)
        api.state._light_sync_pending = False

        with patch.object(api.state.esp, "get_status", side_effect=OSError("down")):
            assert api._lighting_cycle(api.state) is not None
        push_mock.assert_not_called()


# ── Fresh ESP snapshot behind the panel switch (spec §4.5) ───────────────


class TestStatusRefresh:
    """The panel switch derives its next command from ``relay``.

    A stale snapshot makes it send the inverted command, which is exactly
    the "says off while it is on" symptom: the status path must report what
    the ESP says now, and a push must pull the answer back immediately.
    """

    def test_force_refresh_takes_the_physical_relay_from_the_esp(self):
        api.state._esp_status = {"light": {"relay": "on", "currentPercent": 80.0}}
        api.state._esp_status_updated_at = None
        with patch.object(api.state.esp, "get_status") as get_status:
            get_status.return_value = {"light": {"relay": "off", "currentPercent": 0.0}}
            _real_refresh(api.state, force=True)
        get_status.assert_called_once()
        assert api.state._esp_status["light"]["relay"] == "off"
        assert api.state._esp_status_updated_at is not None

    def test_fresh_snapshot_is_reused_without_polling_the_esp(self):
        api.state._esp_status_updated_at = datetime.utcnow()
        with patch.object(api.state.esp, "get_status") as get_status:
            _real_refresh(api.state)
        get_status.assert_not_called()

    def test_unreachable_esp_keeps_the_last_snapshot(self):
        api.state._esp_status = {"light": {"relay": "on", "currentPercent": 80.0}}
        api.state._esp_status_updated_at = None
        with patch.object(api.state.esp, "get_status", side_effect=OSError("down")):
            _real_refresh(api.state, force=True)
        assert api.state._esp_status["light"]["relay"] == "on"

    def test_override_response_follows_the_esp_not_the_cache(self, client):
        # Cache says ON, the ESP reports OFF: the answer must follow the ESP,
        # otherwise the next tap sends the inverted command.
        api.state._esp_status = {"light": {"relay": "on", "currentPercent": 80.0}}
        with patch("bayesian_sprinkler.api._refresh_esp_status", _real_refresh):
            with patch.object(api.state.esp, "get_status") as get_status:
                get_status.return_value = {
                    "light": {
                        "relay": "off",
                        "currentPercent": 0.0,
                        "appliedPwm": 255,
                        "timeSynced": True,
                    },
                }
                body = client.post(
                    "/api/lighting/override", json={"on": False, "percent": 0}
                ).json()
        assert get_status.called
        assert body["relay"] is False
        assert body["currentPercent"] == 0

    def test_status_read_skips_the_poll_when_the_snapshot_is_fresh(self, client):
        api.state._esp_status_updated_at = datetime.utcnow()
        with patch("bayesian_sprinkler.api._refresh_esp_status", _real_refresh):
            with patch.object(api.state.esp, "get_status") as get_status:
                assert client.get("/api/lighting/status").status_code == 200
        get_status.assert_not_called()

    def test_a_successful_push_forces_a_refresh(self, client, push_mock):
        with patch("bayesian_sprinkler.api._refresh_esp_status", _real_refresh):
            with patch.object(api.state.esp, "get_status") as get_status:
                get_status.return_value = {
                    "light": {"relay": "on", "currentPercent": 42.0},
                }
                client.post(
                    "/api/lighting/override", json={"on": True, "percent": 42}
                )
        assert get_status.called
        assert api.state._esp_status["light"]["currentPercent"] == 42.0

    def test_status_is_still_served_when_the_esp_is_unreachable(
        self, client, push_mock
    ):
        # Push and refresh both fail: the answer must keep the last known
        # snapshot instead of wiping it, and flag the retry.
        api.state._esp_status = {"light": {"relay": "on", "currentPercent": 80.0}}
        api.state._esp_status_updated_at = None
        push_mock.side_effect = RuntimeError("ESP unreachable")
        with patch("bayesian_sprinkler.api._refresh_esp_status", _real_refresh):
            with patch.object(api.state.esp, "get_status", side_effect=OSError("down")):
                resp = client.post(
                    "/api/lighting/override", json={"on": True, "percent": 42}
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["syncPending"] is True
        assert body["relay"] is True
        assert body["currentPercent"] == 80.0


# ── Manual overrides skip the soft sunrise/sunset ramp (§3.3) ─────────


def test_manual_override_uses_zero_ramp_but_auto_keeps_configured_one():
    cfg = {"ramp_minutes": 20}
    now = now_local()

    auto = lp.decide(cfg, now, None, None, False)
    assert auto["state"] != "override"
    assert lp.light_payload(auto)["rampMinutes"] == 20

    manual = lp.decide(
        cfg, now, None,
        {"source": "panel", "on": True, "percent": 50, "expires_at": None},
        False,
    )
    assert manual["state"] == "override"
    assert lp.light_payload(manual)["rampMinutes"] == 0


# ── Thermal notifications (spec §4.7 / §4.8) ─────────────────────────


class TestThermalNotifications:
    def _run_cycle_at(self, temperature: float):
        api.state._esp_status = {"air_temperature": temperature}
        return api._lighting_cycle(api.state)

    def test_emergency_notifies_once_per_day(self, client):
        assert self._run_cycle_at(35.0) is not None
        first = client.get("/api/notifications").json()
        titles = [n["title"] for n in first["notifications"]]
        assert "Protezione termica luce" in titles

        # Same day, same condition -> day-scoped dedup, no second row.
        assert self._run_cycle_at(35.5) is not None
        second = client.get("/api/notifications").json()
        assert len(second["notifications"]) == len(first["notifications"])

        history = client.get("/api/lighting/history").json()["history"]
        assert any(
            "Protezione termica" in row["reason"] for row in history
        )

    def test_throttle_notification_and_recovery(self, client):
        assert self._run_cycle_at(32.0) is not None
        titles = [
            n["title"] for n in client.get("/api/notifications").json()["notifications"]
        ]
        assert "Derating termico luce" in titles

        # Cool down below the resume threshold -> normal again.
        decision = self._run_cycle_at(25.0)
        assert decision is not None
        assert decision["thermalState"] == "normal"
        assert decision["emergencyActive"] is False

    def test_derating_reduces_target_in_status(self, client):
        self._run_cycle_at(32.0)
        status = client.get("/api/lighting/status").json()
        assert status["thermalState"] == "throttle"
        assert status["temperature_c"] == 32.0
        if status["mode"] == "auto" and status["inPhotoperiod"]:
            # Proportional cut below the profile intensity.
            assert status["targetPercent"] < status["basePercent"]
