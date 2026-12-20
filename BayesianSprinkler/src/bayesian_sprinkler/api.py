import logging
import json
import os
import re
import secrets
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from threading import Lock
from typing import Literal
from urllib.parse import quote

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator

from bayesian_sprinkler.audit_log import (
    init_audit_table,
    log_event,
    get_log_entries,
    delete_log_entries,
    init_esp_events_table,
    insert_esp_event,
    get_all_log_entries,
    delete_esp_events_older_than,
)
from bayesian_sprinkler.bayesian_network import SmartSprinklerBN
from bayesian_sprinkler import lighting_profiles
from bayesian_sprinkler.database import (
    init_db,
    insert_record,
    insert_plant_telemetry,
    get_plant_telemetry,
    insert_light_record,
    get_light_history,
    get_service_config,
    set_service_config,
    get_all_service_config,
    get_cistern_level,
    set_cistern_level,
    insert_notification,
    notification_exists_with,
    list_notifications,
    mark_notification_opened,
    mark_notification_read,
    mark_all_notifications_read,
    unread_notifications_count,
)
from bayesian_sprinkler.local_time import configure as configure_timezone
from bayesian_sprinkler.local_time import now as now_local
from bayesian_sprinkler.notifier import send_email_alert
from bayesian_sprinkler.sensor_client import ESP32Client, WeatherClient

logger = logging.getLogger(__name__)


class AppState:
    def __init__(self):
        self.config: dict | None = None
        self.bn: SmartSprinklerBN | None = None
        self.esp: ESP32Client | None = None
        self.weather: WeatherClient | None = None
        self.lock = Lock()
        self.scheduler: BackgroundScheduler | None = None
        # Latest ESP status payload, pushed by the ESP via
        # POST /api/esp/status. The server NEVER pulls from the ESP anymore
        # — this is the single source of truth for the app.
        self._esp_status: dict = {}
        self._esp_status_updated_at: datetime | None = None
        self._cached_weather: dict = {
            "cloud_cover": "cloudy",
            "rain_forecast": "no",
            "temperature": None,
            "humidity": None,
        }
        self._water_low_alert: bool = False
        self._cistern_level_ml: float = 30000.0  # default; reset by create_app from config
        self._last_watered_doses: dict[str, float] = {}
        self._service_paused: bool = False
        # Watering behaviour: "automatic" dispenses water as soon as the
        # inference cycle asks for it; "notification" only computes the same
        # doses and notifies the clients instead; "custom" waters the plants
        # whose entry in ``_watering_plan`` is "automatic" and notifies for
        # the ones marked "notification". Persisted in service_config
        # so the portal, the app and the hourly job all agree on it.
        self._watering_mode: str = "automatic"
        # {plant_id: "automatic" | "notification"} — only consulted in
        # "custom" mode; a plant absent from the plan counts as "automatic".
        self._watering_plan: dict[str, str] = {}
        # Grow light (docs/smart_lighting_implementation.md §4). The
        # effective config is config.yaml ``lighting:`` overridden by the
        # service_config key ``lighting_config`` (watering_plan pattern).
        self._lighting_config: dict = {}
        # Manual override from the portal panel or Google Home:
        # {"source": "panel"|"google", "on": bool, "percent": float,
        #  "expires_at": aware datetime | None}. ``None`` = automatic mode.
        self._light_override: dict | None = None
        # Thermal-protection hysteresis flag: set above temp_emergency_c,
        # cleared only below temp_resume_c (owned by apply_derating).
        self._light_emergency: bool = False
        # Last payload pushed to the ESP + retry flag: a failed push keeps
        # the state on the server and is re-sent on the next cycle (§4.6).
        self._light_last_push: dict | None = None
        self._light_sync_pending: bool = False
        # Google Home QUERY/EXECUTE cache (service_config key
        # ``light_state_cache``): {"on": bool, "brightness": 0-100}.
        self._light_state_cache: dict = {"on": False, "brightness": 0}
        # Effective profile seen by the previous cycle — a change against
        # this value is what writes the "rotazione: <profilo>" history row.
        self._light_last_profile: str | None = None
        # Previous thermal state, to notify only on transitions.
        self._light_last_thermal: str | None = None
        # Google Home account linking (spec §6.3): single user, no user
        # table. Codes and access tokens stay in-memory (single-use,
        # 120 s / 1 h); the refresh token is persisted in service_config
        # so a redeploy doesn't orphan Google's grant (401 on intents +
        # invalid_grant on refresh → device offline until re-linking).
        self._google_codes: dict[str, datetime] = {}
        self._google_access: dict[str, datetime] = {}
        self._google_refresh: str | None = None


state = AppState()

# Maximum accepted firmware image size for POST /api/esp/ota. Slightly above
# the ~1.75MB OTA slot so a full valid image always passes.
OTA_MAX_BYTES = 1_800_000


def _plant_soil_thresholds(plant_cfg: dict) -> dict:
    """Per-plant soil-moisture discretisation bounds.

    Each plant may set ``soil_moisture_thresholds: {dry: .., moist: ..}`` so
    the raw sensor % maps to the BN states ``dry`` / ``moist`` / ``wet``
    differently per plant (e.g. drought-tolerant rosemary only counts as
    "dry" below 10 %). Unset keys fall back to the global
    ``thresholds.soil_moisture`` values.
    """
    plant = plant_cfg.get("soil_moisture_thresholds") or {}
    global_sm = state.config.get("thresholds", {}).get("soil_moisture", {})
    return {
        "dry": plant.get("dry", global_sm.get("dry", 35)),
        "moist": plant.get("moist", global_sm.get("moist", 60)),
    }


def _plant_from_message(message: str, plants_cfg: dict) -> str | None:
    """Map a log message containing a badge/display name back to its plant key.

    Messages like ``Watering triggered: Habanero`` or ``Manual watering:
    Naga Morich`` carry the human-readable display name; we match the
    first configured plant whose ``display_name`` appears in the message.
    Returns ``None`` when no plant matches.
    """
    for plant_name, cfg in plants_cfg.items():
        if cfg.get("display_name") in message:
            return plant_name
    return None


# ── Request / Response models ────────────────────────────────────────

class ManualWaterRequest(BaseModel):
    plant_type: str
    dose_ml: float | None = None


# Watering modes understood by the server. Kept as a Literal on the request
# model so FastAPI rejects anything else with a 422. ``custom`` follows the
# per-plant plan sent alongside the mode.
WateringMode = Literal["automatic", "notification", "custom"]

# Per-plant action inside ``custom`` mode.
PlantWateringAction = Literal["automatic", "notification"]


class WateringModeRequest(BaseModel):
    mode: WateringMode
    # Only meaningful for ``custom``: ``{plant_id: "automatic"|"notification"}``.
    # Plants missing from the plan default to ``automatic``.
    plan: dict[str, PlantWateringAction] | None = None


# ── Grow light (docs/smart_lighting_implementation.md §4) ────────────

LightProfile = Literal[
    "ADULT_VEGETATIVE", "FLOWERING_FRUITING", "OVERWINTERING"
]
LightLocation = Literal["indoor", "outdoor"]
LightProfileMode = Literal["auto", "manual"]


class LightingProfilePatch(BaseModel):
    """Partial edit of one growth profile (only provided fields applied)."""

    photoperiod_hours: float | None = Field(default=None, ge=1, le=24)
    intensity_percent: float | None = Field(default=None, ge=0, le=100)
    intensity_range: list[float] | None = None


class LightingConfigRequest(BaseModel):
    """Partial update of the lighting config (spec §4.4 / §4.5).

    Only the fields actually present in the payload are merged over the
    current config, so the portal can save a single field without sending
    the whole section back. Unknown/invalid values are rejected with 422,
    mirroring ``POST /api/service/watering-mode``.
    """

    useLocation: LightLocation | None = None
    profile_mode: LightProfileMode | None = None
    profile: LightProfile | None = None
    photoperiod_start: str | None = Field(
        default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$"
    )
    photoperiod_hours: float | None = Field(default=None, ge=1, le=24)
    ramp_minutes: int | None = Field(default=None, ge=1, le=240)
    temp_derating_start_c: float | None = Field(default=None, ge=0, le=100)
    temp_emergency_c: float | None = Field(default=None, ge=0, le=100)
    temp_resume_c: float | None = Field(default=None, ge=0, le=100)
    driver_max_percent: float | None = Field(default=None, ge=0, le=100)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    tz_longitude: float | None = Field(default=None, ge=-180, le=180)
    profiles: dict[LightProfile, LightingProfilePatch] | None = None
    # Seasonal rotation start dates ("MM-DD"); validated in the endpoint
    # because the pattern has to apply per dict value (422 on malformed).
    seasonal_windows: dict[str, str] | None = None


class LightingOverrideRequest(BaseModel):
    """Manual override from the portal panel (spec §4.5).

    ``clear=True`` drops the override and returns to automatic mode; any
    other request must say whether the light is on. ``expiresAt`` (ISO,
    optional) brings the light back to the previous mode on expiry.
    """

    clear: bool = False
    on: bool | None = None
    percent: float | None = Field(default=None, ge=0, le=100)
    expiresAt: datetime | None = None

    @model_validator(mode="after")
    def _require_on_unless_clear(self):
        if not self.clear and self.on is None:
            raise ValueError("'on' is required unless 'clear' is true")
        return self


class EvidenceNode(BaseModel):
    label: str
    score: int
    icon: str


class PlantStatus(BaseModel):
    plant_id: str
    probability_of_need: float
    threshold: float
    soil_moisture: float | None
    evidence_nodes: list[EvidenceNode]


class WeatherResponse(BaseModel):
    temperature: float | None
    humidity: float | None
    cloud_cover: str
    rain_forecast: str
    # Provenance of each reading: "esp" when the DHT delivered a live value,
    # "web" when we fell back to the forecast because the ESP reported an
    # invalid reading (-1 / nan). Lets the UI show a small icon hinting that
    # the value is not measured on-site.
    temperature_source: str = "esp"
    humidity_source: str = "esp"


class PlantStatusResponse(BaseModel):
    plants: list[PlantStatus]


class DashboardResponse(BaseModel):
    esp: dict
    esp_healthy: bool
    water_low_alert: bool
    plants: list[PlantStatus]
    weather: WeatherResponse
    pump_on: bool


# ── ESP event-log model ──────────────────────────────────────────────

# Categories the ESP is allowed to report. Anything else is rejected so a buggy
# or outdated firmware cannot spam arbitrary rows into esp_events.
_VALID_EVENT_CATEGORIES = {
    "system", "network", "calibration", "sensor", "command",
    "watering", "water_low", "ota", "error", "alert",
}

# Closed set of valid log levels — kept in sync with log_levels.LOG_LEVELS.
# Pydantic enforces the same regex on incoming EspEvent payloads so the ESP
# can't inject arbitrary level strings.
_VALID_LEVELS_PATTERN = r"^(debug|info|warn|error)$"


class EspEvent(BaseModel):
    ts: int | None = None          # epoch seconds (UTC) as clocked by the ESP
    fw: str | None = None
    level: str = Field(default="info", pattern=_VALID_LEVELS_PATTERN)
    category: str = "system"
    event: str = "unknown"
    message: str = ""
    details: dict | list | str | None = None


class EspEventsBatch(BaseModel):
    events: list[EspEvent]


# ── Lifespan ────────────────────────────────────────────────────────

# The hourly inference job id, reused by the schedule/unschedule helpers so
# the pause/resume endpoints and the lifespan create/remove the exact same job.
INFERENCE_JOB_ID = "inference_cycle"


def _schedule_inference(st: AppState) -> None:
    """(Re)create the hourly inference job.

    Used at startup when the service is not paused and by
    ``POST /api/service/resume``. ``replace_existing`` guarantees a stray
    job is never duplicated.
    """
    assert st.scheduler is not None
    st.scheduler.add_job(
        func=lambda: _inference_cycle(st),
        trigger=CronTrigger(minute=4),
        id=INFERENCE_JOB_ID,
        replace_existing=True,
    )


def _unschedule_inference(st: AppState) -> None:
    """Remove the hourly inference job.

    Tolerates a job that is already gone (pause called twice, or the service
    started already paused).
    """
    if st.scheduler is None:
        return
    try:
        st.scheduler.remove_job(INFERENCE_JOB_ID)
    except Exception:
        pass  # APScheduler raises JobLookupError when the job is absent


def _load_watering_plan() -> dict[str, str]:
    """Read the persisted per-plant plan, dropping malformed/unknown entries.

    Stored as a JSON blob in ``service_config`` so the portal, the app and
    the hourly job all see the same plan. Anything unexpected degrades to an
    empty plan (= every plant automatic) rather than failing startup.
    """
    raw = get_service_config("watering_plan")
    if not raw:
        return {}
    try:
        saved = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Ignoring malformed watering_plan in service_config")
        return {}
    if not isinstance(saved, dict):
        return {}
    return {
        plant: action
        for plant, action in saved.items()
        if action in ("automatic", "notification")
    }


def _full_watering_plan(plan: dict) -> dict[str, str]:
    """Expand a partial plan to every configured plant (missing → automatic)."""
    plants = (state.config or {}).get("plants", {})
    return {
        name: "notification" if plan.get(name) == "notification" else "automatic"
        for name in plants
    }


# ── Grow light core (docs/smart_lighting_implementation.md §4) ───────

# The lighting job runs every few minutes (the photoperiod edges and the
# seasonal rotation only need minute-level granularity) and is independent
# from the irrigation inference job: pausing watering does not stop the
# light, whose rhythm the plants depend on.
LIGHTING_JOB_ID = "lighting_cycle"

# How old an ESP snapshot may be and still be trusted to decide whether the
# device needs a resync (``_light_esp_diverges``). The lighting cycle runs
# every 5 min; a snapshot older than this means the ESP is unreachable and
# the regular ``sync_pending`` retry already covers that case.
ESP_RECONCILE_MAX_AGE_S = 90

# ── Google Smart Home (docs/smart_lighting_implementation.md §6) ──────
# Single-user action: one dimmable device ("Sole"), one agent user and
# in-memory OAuth lifetimes (no user table, spec §6.3).
GOOGLE_AGENT_USER_ID = "smartsprinkler-user"
GOOGLE_DEVICE_ID = "sole"
GOOGLE_TOKEN_TTL_SECONDS = 3600
GOOGLE_CODE_TTL_SECONDS = 120


def _merge_lighting_config(base: dict, override: dict) -> dict:
    """Merge service_config overrides over the config.yaml defaults.

    Shallow everywhere except ``profiles``, which merges per profile so a
    partial edit (e.g. only ``intensity_percent``) keeps the untouched
    fields of that profile (spec §4.4: profiles are edited as a state but
    never lose their unspecified fields).
    """
    merged = {**(base or {}), **(override or {})}
    base_profiles = (base or {}).get("profiles")
    over_profiles = (override or {}).get("profiles")
    if isinstance(base_profiles, dict) and isinstance(over_profiles, dict):
        profiles = {name: dict(values) for name, values in base_profiles.items()}
        for name, values in over_profiles.items():
            if isinstance(values, dict) and isinstance(profiles.get(name), dict):
                profiles[name] = {**profiles[name], **values}
            else:
                profiles[name] = values
        merged["profiles"] = profiles
    return merged


def _effective_lighting_config() -> dict:
    """config.yaml ``lighting:`` overlaid with service_config overrides,
    with every profile completed over the module defaults so partial
    configs can never produce a profile missing its fields."""
    merged = _merge_lighting_config(
        (state.config or {}).get("lighting") or {}, state._lighting_config
    )
    raw_profiles = merged.get("profiles") or {}
    merged["profiles"] = {
        name: {
            **lighting_profiles.DEFAULT_PROFILES[name],
            **(raw_profiles.get(name) or {}),
        }
        for name in lighting_profiles.PROFILE_NAMES
    }
    return merged


def _load_lighting_config() -> dict:
    """Persisted lighting overrides from service_config (watering_plan
    pattern). Anything malformed degrades to an empty dict (= config.yaml
    defaults) rather than failing startup."""
    raw = get_service_config("lighting_config")
    if not raw:
        return {}
    try:
        saved = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Ignoring malformed lighting_config in service_config")
        return {}
    return saved if isinstance(saved, dict) else {}


def _load_light_state_cache() -> dict:
    """Google Home QUERY cache (service_config ``light_state_cache``)."""
    raw = get_service_config("light_state_cache")
    if raw:
        try:
            saved = json.loads(raw)
            if isinstance(saved, dict) and "on" in saved and "brightness" in saved:
                return {"on": bool(saved["on"]), "brightness": int(saved["brightness"])}
        except (TypeError, ValueError):
            logger.warning("Ignoring malformed light_state_cache in service_config")
    return {"on": False, "brightness": 0}


def _light_temperature(st: AppState) -> float | None:
    """Ambient temperature for the thermal derating: live ESP reading
    first, cached forecast as fallback (same resolution order as the
    irrigation cycle), ``None`` when neither source has a usable value."""
    temp, _t_src, _humid, _h_src = _resolve_ambient(
        st._esp_status, st._cached_weather
    )
    return temp


def _as_bool(value) -> bool | None:
    """Coerce the ESP's text serialisation (``"on"``/``"1"``/``true``) to a
    bool; ``None`` when the value is missing or unrecognised."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("on", "1", "true", "yes"):
            return True
        if text in ("off", "0", "false", "no"):
            return False
    return None


def _expire_light_override(st: AppState, now: datetime) -> bool:
    """Drop an override past its ``expires_at`` (spec §4.5: expiry returns
    to the previous mode). Returns True when one expired this cycle."""
    override = st._light_override
    if override is None:
        return False
    expires_at = override.get("expires_at")
    if expires_at is None or now < expires_at:
        return False
    st._light_override = None
    log_event(
        "lighting",
        "Lighting override expired",
        details=(
            f"source={override.get('source')} "
            f"percent={override.get('percent')} → automatica"
        ),
        level="info",
    )
    return True


def _light_current_percent(st: AppState, decision: dict) -> float:
    """Best-known current intensity: the ESP-reported value when it sent a
    ``light`` block, otherwise the target while the relay is on, else 0."""
    esp_light = st._esp_status.get("light")
    reported = _to_float(esp_light.get("currentPercent")) if isinstance(esp_light, dict) else None
    if reported is not None:
        return reported
    return float(decision["targetPercent"]) if decision["targetPercent"] > 0 else 0.0


def _push_light(st: AppState, decision: dict) -> bool:
    """Send the resolved config to the ESP via ``POST /light`` (§4.6).

    A failed push never loses state: the decision stays on the server and
    ``_light_sync_pending`` keeps the payload flagged for the next cycle.
    """
    payload = lighting_profiles.light_payload(decision)
    if st.esp is None:
        st._light_sync_pending = True
        return False
    try:
        st.esp.post_light(payload)
    except Exception as exc:
        st._light_sync_pending = True
        logger.warning(
            "Light config push to ESP failed — will retry next cycle: %s", exc
        )
        return False
    st._light_sync_pending = False
    st._light_last_push = payload
    # The ESP acted on this command: pull its report back immediately so the
    # panel switch does not keep reasoning on the previous relay position.
    _refresh_esp_status(st, force=True)
    return True


def _light_esp_diverges(st: AppState, payload: dict) -> bool:
    """True when the ESP's *reported* light config contradicts ours.

    The firmware boots into a fail-safe (``mode: off``,
    ``autoEnabled: false``) and only ``POST /light`` takes it out of it.
    After a reboot — or a push that was lost while another actor was
    driving the same ESP — our own payload stays byte-identical, so
    ``payload_changed`` never fires and the device would stay dark
    forever while the backend believes the light is on.

    Only a *fresh* snapshot may judge: a stale one means the ESP is
    unreachable (nothing to reconcile against — the ``sync_pending``
    retry already covers an offline device), and a firmware that does
    not report its light config is left alone.
    """
    updated = st._esp_status_updated_at
    if updated is None:
        return False
    if (datetime.utcnow() - updated).total_seconds() > ESP_RECONCILE_MAX_AGE_S:
        return False
    reported = st._esp_status.get("light")
    if not isinstance(reported, dict) or "mode" not in reported:
        return False
    if str(reported.get("mode")) != payload["mode"]:
        return True
    return (
        "autoEnabled" in reported
        and bool(reported["autoEnabled"]) != bool(payload["autoEnabled"])
    )


def _update_light_state_cache(st: AppState, decision: dict) -> None:
    """Refresh the Google Home state cache (spec §6.2), persisted only
    when the values actually change to avoid a DB write per cycle."""
    cache = {
        "on": bool(decision["targetPercent"] > 0),
        "brightness": int(round(decision["targetPercent"])),
    }
    current = {
        "on": st._light_state_cache.get("on"),
        "brightness": st._light_state_cache.get("brightness"),
    }
    if cache != current:
        st._light_state_cache = cache
        set_service_config("light_state_cache", json.dumps(cache))


def _record_light_decision(st: AppState, decision: dict, reason: str) -> None:
    """One ``light_history`` row for the given decision/reason."""
    insert_light_record(
        mode=decision["mode"],
        profile=decision["profile"],
        current_percent=_light_current_percent(st, decision),
        target_percent=decision["targetPercent"],
        relay=decision["targetPercent"] > 0,
        state=decision["state"],
        temperature_c=decision["temperature_c"],
        reason=reason,
    )


def _notify_light_thermal(kind: str) -> None:
    """Day-scoped notification on thermal-protection transitions (§4.7).

    Title/body are static per kind on purpose: ``notification_exists_with``
    dedups on (title, body, current day), so a fluctuating temperature
    would otherwise re-notify on every cycle.
    """
    if kind == "emergency":
        title = "Protezione termica luce"
        body = (
            "Luce spenta per surriscaldamento: si riattiva solo quando la "
            "temperatura scende sotto la soglia di ripresa."
        )
    else:
        title = "Derating termico luce"
        body = (
            "Intensità della luce ridotta automaticamente per temperatura "
            "elevata."
        )
    if notification_exists_with(title, body):
        return
    insert_notification("lighting", {}, title, body)


def _decide_now(st: AppState, now: datetime | None = None) -> dict:
    """Current lighting decision without side effects (status endpoint)."""
    return lighting_profiles.decide(
        _effective_lighting_config(),
        now or now_local(),
        _light_temperature(st),
        st._light_override,
        st._light_emergency,
    )


def _apply_and_sync(st: AppState, reason: str) -> dict:
    """Recompute after an accepted config/override change: push to the ESP,
    write the history row and refresh the Google cache (spec §4.6)."""
    now = now_local()
    _expire_light_override(st, now)
    decision = lighting_profiles.decide(
        _effective_lighting_config(), now, _light_temperature(st),
        st._light_override, st._light_emergency,
    )
    st._light_emergency = decision["emergencyActive"]
    _push_light(st, decision)
    _record_light_decision(st, decision, reason)
    st._light_last_profile = decision["profile"]
    st._light_last_thermal = decision["thermalState"]
    _update_light_state_cache(st, decision)
    return decision


def _lighting_cycle(st: AppState, source: str = "scheduled") -> dict | None:
    """One grow-light decision cycle (scheduler + startup + retries).

    Computes the effective decision (profile/rotation, photoperiod,
    override, thermal derating), pushes it to the ESP when the payload
    changed or a previous push is still pending, writes ``light_history``
    rows only on meaningful transitions and notifies on thermal
    protection. Never raises: a failed push just flags the retry (§4.6).
    """
    try:
        now = now_local()
        expired = _expire_light_override(st, now)
        decision = lighting_profiles.decide(
            _effective_lighting_config(), now, _light_temperature(st),
            st._light_override, st._light_emergency,
        )
        st._light_emergency = decision["emergencyActive"]

        rotation = (
            decision["profile_source"] == "seasonal_rotation"
            and st._light_last_profile is not None
            and st._light_last_profile != decision["profile"]
            # Spec §4.2: outdoor suppresses the automatic side entirely, so
            # no rotation row is written while autoSuppressed.
            and not decision["autoSuppressed"]
        )
        payload = lighting_profiles.light_payload(decision)
        payload_changed = payload != st._light_last_push
        needs_push = (
            st._light_sync_pending
            or payload_changed
            or rotation
            or source in ("config", "override", "startup")
        )
        if not needs_push and st._esp_status_updated_at is not None:
            # Reconcile (spec §4.6): our payload can be byte-identical while
            # the ESP lost it — a reboot lands in the boot fail-safe
            # (mode off / autoEnabled false) and nothing would ever push
            # again, leaving the light dark while the backend reports it
            # on. A fresh diverging report forces the resync; a stale one
            # is left to the sync_pending retry (ESP unreachable).
            _refresh_esp_status(st, max_age_s=ESP_RECONCILE_MAX_AGE_S)
            if _light_esp_diverges(st, payload):
                logger.warning(
                    "ESP light config diverges from the decision "
                    "(reported=%s, ours mode=%s autoEnabled=%s) — forcing resync",
                    st._esp_status.get("light"),
                    payload["mode"],
                    payload["autoEnabled"],
                )
                needs_push = True
        if needs_push:
            _push_light(st, decision)

        reasons: list[str] = []
        if rotation:
            reasons.append(f"rotazione: {decision['profile']}")
            log_event(
                "lighting",
                f"Lighting profile rotated: {decision['profile']}",
                details=(
                    f"previous={st._light_last_profile} "
                    f"next={decision['profile']} "
                    f"next_switch_at={decision['next_switch_at']}"
                ),
                level="info",
            )
        if expired:
            reasons.append("override scaduto — ritorno automatica")

        thermal = decision["thermalState"]
        thermal_changed = thermal != st._light_last_thermal
        if thermal_changed and thermal in ("throttle", "emergency_off"):
            reasons.append(decision["decision"])
            _notify_light_thermal(
                "emergency" if thermal == "emergency_off" else "throttle"
            )
        st._light_last_thermal = thermal

        if not reasons and (payload_changed or st._light_last_profile is None):
            # First cycle of the process (baseline row) or a real change in
            # mode/target/window — the decision text is the reason.
            reasons.append(decision["decision"])

        for reason in reasons:
            _record_light_decision(st, decision, reason)

        st._light_last_profile = decision["profile"]
        _update_light_state_cache(st, decision)
        return decision
    except Exception:
        logger.exception("Lighting cycle failed (source=%s)", source)
        return None


def _apply_light_override(st: AppState, on: bool, percent: float | None,
                          expires_at: datetime | None, source: str) -> dict:
    """Set a manual override (portal panel or Google Home, §6.4).

    Works in every position: manual commands are never suppressed by
    ``useLocation: outdoor``, only the automatic side is. Thermal
    protection still applies on top inside ``decide``.
    """
    now = now_local()
    if expires_at is not None and expires_at.tzinfo is None:
        # Naive ISO payloads are interpreted in local time so they can be
        # compared against the aware ``now`` without a TypeError.
        expires_at = expires_at.replace(tzinfo=now.tzinfo)
    if on and percent is None:
        # Google's OnOff carries no brightness: restore the last level.
        percent = float(st._light_state_cache.get("brightness") or 100)
    st._light_override = {
        "source": source,
        "on": bool(on),
        "percent": float(percent or 0.0),
        "expires_at": expires_at,
    }
    reason = (
        f"override {source} — {float(percent or 0):.0f}%"
        if on else f"override {source} — spenta"
    )
    log_event(
        "lighting",
        f"Lighting override applied ({source})",
        details=(
            f"on={on} percent={percent} "
            f"expires_at={expires_at.isoformat() if expires_at else 'none'}"
        ),
        level="info",
    )
    return _apply_and_sync(st, reason)


def _clear_light_override(st: AppState) -> dict:
    """Drop the override and return to automatic mode (§6.4)."""
    st._light_override = None
    log_event(
        "lighting",
        "Lighting override cleared",
        details="ritorno alla modalità automatica",
        level="info",
    )
    return _apply_and_sync(st, "automatica ripristinata")


def _light_override_payload(st: AppState) -> dict | None:
    """JSON-safe view of the active override for the status endpoint."""
    override = st._light_override
    if override is None:
        return None
    expires_at = override.get("expires_at")
    return {
        "source": override.get("source", "panel"),
        "on": bool(override.get("on")),
        "percent": float(override.get("percent") or 0),
        "expiresAt": expires_at.isoformat() if expires_at else None,
    }


def _light_status_payload(st: AppState) -> dict:
    """``GET /api/lighting/status`` body (spec §4.5): the live decision
    plus what the ESP last reported about the physical light."""
    # The switch on the panel reads ``relay`` from here to decide the next
    # command, so the snapshot must be fresh: the ESP can flip the relay on
    # its own (anti-chattering release, thermal, photoperiod) between pushes.
    _refresh_esp_status(st)
    decision = _decide_now(st)
    esp_light = st._esp_status.get("light")
    esp_light = esp_light if isinstance(esp_light, dict) else {}

    target = float(decision["targetPercent"])
    relay = _as_bool(esp_light.get("relay"))
    if relay is None:
        relay = target > 0
    current = _light_current_percent(st, decision)
    pwm = _to_float(esp_light.get("appliedPwm"))
    if pwm is None:
        # Inverted Vactrol: 100 % light = PWM 0 (spec §1). 12-bit duty
        # (spec §3.2): the firmware reports 0..4095, so the offline
        # fallback must use the same scale.
        pwm = round((100.0 - target) / 100.0 * 4095)
    time_synced = _as_bool(esp_light.get("timeSynced"))

    return {
        "mode": decision["mode"],
        "state": decision["state"],
        "decision": decision["decision"],
        "profile": decision["profile"],
        "profile_label": decision["profile_label"],
        "profile_mode": decision["profile_mode"],
        "profile_source": decision["profile_source"],
        "next_switch_at": decision["next_switch_at"],
        "useLocation": decision["useLocation"],
        "autoSuppressed": decision["autoSuppressed"],
        "reason": decision["suppression_reason"],
        "autoEnabled": decision["autoEnabled"],
        "photoperiod_start": decision["photoperiod_start"],
        "photoperiod_end": decision["photoperiod_end"],
        "inPhotoperiod": decision["inPhotoperiod"],
        "basePercent": decision["basePercent"],
        "targetPercent": decision["targetPercent"],
        "thermalState": decision["thermalState"],
        "emergencyActive": decision["emergencyActive"],
        "temperature_c": decision["temperature_c"],
        "rampMinutes": decision["rampMinutes"],
        "relay": bool(relay),
        "currentPercent": round(current, 1),
        "pwm": int(pwm),
        "timeSynced": time_synced,
        "override": _light_override_payload(st),
        "syncPending": st._light_sync_pending,
        "config": _effective_lighting_config(),
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 15-day on-server retention for ESP events (matches the firmware's own
    # on-device rotation).
    deleted = delete_esp_events_older_than(15)
    if deleted:
        logger.info("Pruned %d stale ESP events (retention 15 days)", deleted)
    state._service_paused = get_service_config("paused", "0") == "1"
    saved_mode = get_service_config("watering_mode", "automatic")
    state._watering_mode = (
        saved_mode
        if saved_mode in ("automatic", "notification", "custom")
        else "automatic"
    )
    state._watering_plan = _load_watering_plan()
    state.scheduler = BackgroundScheduler()
    state.scheduler.add_job(
        func=lambda: _poll_weather(state),
        trigger=IntervalTrigger(minutes=30),
        id="weather_poll",
        replace_existing=True,
    )
    # Grow light: independent from the irrigation job — pausing watering
    # must not stop the photoperiod the plants depend on (spec §4.6).
    state.scheduler.add_job(
        func=lambda: _lighting_cycle(state),
        trigger=IntervalTrigger(minutes=5),
        id=LIGHTING_JOB_ID,
        replace_existing=True,
    )
    # The inference job is only scheduled when the service is active. When it
    # is paused (persisted across restarts), the job does not exist at all —
    # resume recreates it on demand.
    if not state._service_paused:
        _schedule_inference(state)
    state.scheduler.start()
    _poll_weather(state)
    if not state._service_paused:
        _inference_cycle(state)
    # First lighting push: the firmware keeps ``autoEnabled: false`` (no
    # scheduled ignition) until the backend sends its resolved config —
    # fail-safe default, spec §1. Runs regardless of the watering pause.
    _lighting_cycle(state, source="startup")
    logger.info("API server started — scheduler running")
    yield
    if state.scheduler:
        state.scheduler.shutdown(wait=False)
    logger.info("API server stopped")


def create_app(config: dict) -> FastAPI:
    # Create/upgrade the DB schema before anything queries it. ``create_app``
    # runs before the lifespan, and it already reads persisted state (cistern
    # level), so a fresh/reinstalled server with an empty DB must have the
    # tables present at this point.
    init_db()
    init_audit_table()
    init_esp_events_table()
    state.config = config
    # Grow light runtime state. Loaded here (not in the lifespan) because
    # the test suite builds the app without entering the lifespan context,
    # and every create_app must start from persisted state + clean runtime
    # flags instead of leaking the previous instance's singleton values.
    state._lighting_config = _load_lighting_config()
    state._light_state_cache = _load_light_state_cache()
    state._light_override = None
    state._light_emergency = False
    state._light_last_push = None
    state._light_sync_pending = False
    state._light_last_profile = None
    state._light_last_thermal = None
    # Google Home OAuth: codes/access tokens are short-lived and live in
    # memory only, but the refresh token is reloaded from service_config —
    # without it every redeploy wiped Google's grant and the integration
    # went offline (spec §6.3, single user, no user table).
    state._google_codes = {}
    state._google_access = {}
    state._google_refresh = get_service_config("google_refresh_token")
    configure_timezone(config.get("timezone", "Europe/Rome"))
    state.bn = SmartSprinklerBN(config["plants"])
    state.esp = ESP32Client(
        base_url=config["esp"]["base_url"],
        thresholds=config["thresholds"],
    )
    state.weather = WeatherClient(
        latitude=config["weather"]["latitude"],
        longitude=config["weather"]["longitude"],
        cloud_threshold=config["weather"]["cloud_cover_threshold"],
    )
    # Restore persisted cistern level (falls back to configured capacity on
    # first run or if the DB row is missing).
    cistern_capacity = float(config.get("cistern_capacity_ml", 30000))
    state._cistern_level_ml = get_cistern_level(default_ml=cistern_capacity)
    app = FastAPI(lifespan=lifespan, title="BayesianSprinkler")
    extra_origins = [
        o.strip()
        for o in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",")
        if o.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            *extra_origins,
        ],
        # Also accept any RFC1918 private-network host so the web UI works
        # from phones / tablets on the LAN without editing this list every
        # time the router hands out a new IP. Public origins still need to
        # be added to ``allow_origins`` explicitly.
        allow_origin_regex=(
            r"^http://("
            r"localhost|127\.0\.0\.1"
            r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|192\.168\.\d{1,3}\.\d{1,3}"
            r"|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r")(:\d+)?$"
        ),
        # The ESP firmware is the one pushing to POST /api/esp/status; it
        # doesn't send an Origin header so we add a wildcard for the
        # status push endpoint specifically via the per-route allow below.
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    _register_routes(app)

    # Mount the interactive simulation router (optional: silently no-op if
    # the engine module is missing — e.g. slim production builds).
    try:
        from bayesian_sprinkler.simulation_router import create_router
        app.include_router(create_router())
    except Exception:  # pragma: no cover
        logger.exception("Failed to mount simulation router")

    return app


def _build_evidence_nodes(soil: str, temp: str, humid: str, cloud: str, rain: str) -> list[EvidenceNode]:
    soil_score = {"dry": 100, "moist": 30, "wet": 0}[soil]
    temp_score = {"high": 80, "medium": 40, "low": 0}[temp]
    humid_score = {"low": 60, "medium": 30, "high": 0}[humid]
    cloud_score = {"clear": 50, "cloudy": 0}[cloud]
    rain_score = {"no": 20, "yes": -60}[rain]

    return [
        EvidenceNode(label="Soil Moisture", score=soil_score, icon="water_drop"),
        EvidenceNode(label="Temperature", score=temp_score, icon="thermostat"),
        EvidenceNode(label="Humidity", score=humid_score, icon="air"),
        EvidenceNode(label="Cloud Cover", score=cloud_score, icon="cloud"),
        EvidenceNode(label="Rain Forecast", score=rain_score, icon="cloudy_snowing"),
    ]


def _poll_weather(st: AppState):
    try:
        st._cached_weather = st.weather.fetch()
    except Exception:
        logger.warning("Weather fetch failed — keeping previous cache")


def _to_float(value) -> float | None:
    """Coerce a value to ``float``, tolerating the text payloads the ESP
    serialises (e.g. ``"21.5"``, ``"nan"``, ``"undef"``). Returns ``None``
    when the value is missing or not a usable number so callers can
    fall back to cached weather instead of crashing on a ``<`` compare.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("", "nan", "null", "none", "undef", "-"):
            return None
        try:
            return float(value.strip())
        except (ValueError, TypeError):
            return None
    return None


def _resolve_ambient(esp_status: dict, wx: dict) -> tuple[float | None, str, float | None, str]:
    """Resolve ambient temperature/humidity with a web fallback.

    Returns ``(temperature, temperature_source, humidity, humidity_source)``
    where each source is ``"esp"`` when the ESP reported a usable value
    (>= 0) and ``"web"`` when we substituted the cached forecast because the
    reading was missing or invalid (``-1`` / ``nan``). Values remain
    ``None`` only when BOTH sources are empty.
    """
    raw_temp = _to_float(esp_status.get("air_temperature"))
    raw_humid = _to_float(esp_status.get("air_humidity"))

    if raw_temp is None or raw_temp < 0:
        raw_temp = _to_float(wx.get("temperature"))
        temp_source = "web"
    else:
        temp_source = "esp"

    if raw_humid is None or raw_humid < 0:
        raw_humid = _to_float(wx.get("humidity"))
        humid_source = "web"
    else:
        humid_source = "esp"

    return raw_temp, temp_source, raw_humid, humid_source


def _register_routes(app: FastAPI):
    @app.get(
        "/api/cistern",
        tags=["Cistern"],
        summary="Current cistern level estimate",
    )
    def cistern_status() -> dict:
        capacity = float(state.config.get("cistern_capacity_ml", 30000))
        level = float(state._cistern_level_ml)
        pct = (level / capacity * 100.0) if capacity > 0 else 0.0
        return {
            "level_ml": level,
            "capacity_ml": capacity,
            "level_pct": round(pct, 1),
            "water_low_alert": state._water_low_alert,
        }

    @app.post(
        "/api/cistern/refill",
        tags=["Cistern"],
        summary=(
            "Force the cistern estimate back to full. Mirrors what happens "
            "automatically when the water_low_alert sensor transitions from "
            "on → off. Useful for ops/testing without physically refilling."
        ),
    )
    def cistern_refill() -> dict:
        capacity = float(state.config.get("cistern_capacity_ml", 30000))
        previous_level = float(state._cistern_level_ml)
        state._cistern_level_ml = capacity
        set_cistern_level(capacity)
        # Also clear the alert since the cistern is now full.
        state._water_low_alert = False
        logger.info(
            "Cistern manually refilled: %.0f mL → %.0f mL", previous_level, capacity
        )
        log_event(
            "alert",
            "Cistern manually refilled",
            details=(
                f"previous_level={previous_level:.0f}mL "
                f"new_level={capacity:.0f}mL (manual override via API)"
            ),
            level="info",
        )
        return {
            "level_ml": state._cistern_level_ml,
            "capacity_ml": capacity,
            "refilled_from_ml": previous_level,
        }

    @app.get(
        "/api/esp/status",
        tags=["ESP"],
        summary=(
            "Last ESP status payload observed by the server. The server "
            "already reads the ESP during its scheduled inference cycles, "
            "so this is the most recent snapshot — no extra polling. The "
            "mobile app should call this endpoint instead of hitting the "
            "ESP directly."
        ),
    )
    def esp_status() -> dict:
        payload = dict(state._esp_status)
        payload["server_received_at"] = (
            state._esp_status_updated_at.isoformat() + "Z"
            if state._esp_status_updated_at else None
        )
        return payload

    @app.get(
        "/api/esp/version",
        tags=["ESP"],
        summary="ESP firmware version (relayed from GET /health)",
        responses={
            200: {"description": "Firmware version as reported by the ESP"},
        },
    )
    def esp_firmware_version():
        version = state.esp.get_firmware_version()
        return {"version": version if version is not None else "-"}

    @app.post(
        "/api/esp/events",
        tags=["ESP"],
        summary="Ingest ESP event-log batches (pushed by the firmware)",
        responses={
            200: {
                "description": "Accepted event count + server time (clock fallback for the ESP)",
            },
        },
    )
    def esp_events_push(batch: EspEventsBatch):
        accepted = 0
        for ev in batch.events:
            if ev.category not in _VALID_EVENT_CATEGORIES:
                continue
            insert_esp_event(ev.model_dump(exclude_none=True))
            accepted += 1
        # ``server_time`` doubles as a NTP-free clock source for the ESP when
        # it can't reach an NTP server (see EventPublisher on the firmware).
        return {"accepted": accepted, "server_time": int(time.time())}

    @app.get(
        "/api/logs",
        tags=["System"],
        summary="Audit + ESP event log (combined or per-source)",
        responses={200: {"description": "Log entries, newest first, each with a source tag"}},
    )
    def logs(
        source: str = "all",
        filter: str | None = None,
        category: str | None = None,
        level_min: str = "info",
        limit: int = 200,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        # Default level_min = "info": hides debug noise. Pass "debug" to see
        # everything, "warn"/"error" to focus on problems.
        rows = get_all_log_entries(
            source=source,
            filter_text=filter,
            category=category,
            level_min=level_min,
            limit=limit,
            start_date=start_date,
            end_date=end_date,
        )
        return {
            "entries": [
                {
                    "id": row["id"],
                    "timestamp": row["timestamp"],
                    "source": row["source"],
                    "category": row["category"],
                    "message": row["message"],
                    "details": row["details"],
                    "level": row["level"],
                    "event": row["event"],
                    "fw": row["fw"],
                }
                for row in rows
            ],
            "count": len(rows),
            "source": source,
            "filter": filter,
            "category": category,
            "level_min": level_min,
        }

    @app.delete(
        "/api/logs",
        tags=["System"],
        summary="Clear log entries (server, ESP, or both)",
        description=(
            "Deletes entries matching the optional date range (start_date / "
            "end_date, format YYYY-MM-DD, inclusive). ``source`` selects "
            "which log is affected: server, esp, or all. Without a date range "
            "the selected log(s) are fully cleared."
        ),
    )
    def logs_clear(
        source: str = "all",
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        from bayesian_sprinkler.audit_log import (
            delete_log_entries as _delete_server_log,
            delete_esp_events,
        )
        deleted = 0
        if source in ("all", "server"):
            deleted += _delete_server_log(start_date=start_date, end_date=end_date)
        if source in ("all", "esp"):
            deleted += delete_esp_events(start_date=start_date, end_date=end_date)
        return {"status": "ok", "deleted": deleted, "source": source}

    @app.get(
        "/api/logs/export",
        tags=["System"],
        summary="Download combined log as CSV",
        responses={
            200: {
                "description": "CSV file (server + ESP events)",
                "content": {"text/csv": {}},
            },
        },
    )
    def logs_export(
        source: str = "all",
        filter: str | None = None,
        category: str | None = None,
        level_min: str = "info",
    ):
        from fastapi.responses import StreamingResponse
        import csv
        import io

        rows = get_all_log_entries(
            source=source, filter_text=filter, category=category,
            level_min=level_min, limit=1_000_000,
        )

        def csv_gen():
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                ["id", "timestamp", "source", "category", "level", "event", "fw", "message", "details"]
            )
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
            for row in rows:
                writer.writerow([
                    row["id"],
                    row["timestamp"],
                    row["source"],
                    row["category"],
                    row["level"] or "",
                    row["event"] or "",
                    row["fw"] or "",
                    row["message"],
                    row["details"] or "",
                ])
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()

        filename = f"logs_{now_local().strftime('%Y%m%d_%H%M%S')}.csv"
        return StreamingResponse(
            csv_gen(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post(
        "/api/esp/ota",
        tags=["ESP"],
        summary="Upload a firmware image and stream it to the ESP",
        responses={
            200: {"description": "Firmware flashed successfully"},
            400: {"description": "Invalid file (extension or size)"},
            502: {"description": "ESP unreachable or upload failed"},
        },
    )
    def esp_ota(file: UploadFile = File(...)):
        if not (file.filename or "").lower().endswith(".bin"):
            raise HTTPException(400, "Expected a .bin firmware image")
        if file.size and file.size > OTA_MAX_BYTES:
            raise HTTPException(400, f"Firmware too large (max {OTA_MAX_BYTES} bytes)")
        old_version = None
        try:
            old_version = state.esp.get_firmware_version()
        except Exception:
            pass  # optional: version relay must never block the update
        try:
            state.esp.ota_update(file.filename or "firmware.bin", file.file)
        except Exception as e:
            logger.error("OTA upload to ESP failed: %s", e)
            log_event("ota", "Firmware update failed",
                      details=(
                          f"filename={file.filename} old_fw={old_version} "
                          f"error={e}"
                      ),
                      level="error")
            raise HTTPException(502, f"ESP unreachable or update failed: {e}")
        log_event("ota", "Firmware update completed",
                  details=f"filename={file.filename} old_fw={old_version}",
                  level="info")
        return {"status": "ok", "filename": file.filename}

    @app.post(
        "/api/plants/manual-water",
        tags=["Plants"],
        summary="Trigger manual watering for a plant",
        responses={
            200: {"description": "Watering triggered successfully"},
            422: {"description": "Unknown plant type"},
            503: {"description": "Water level low — blocked"},
        },
    )
    def manual_water(req: ManualWaterRequest):
        if req.plant_type not in state.config["plants"]:
            raise HTTPException(422, f"Unknown plant: {req.plant_type}")

        status = state.esp.get_status()
        _capture_esp_status(state, status)
        wx = state.weather.fetch()
        cfg = state.config["plants"][req.plant_type]

        soil = state.esp.discretize_soil_moisture(float(status["soil_moisture"]))
        raw_temp, _tsrc, raw_humid, _hsrc = _resolve_ambient(status or {}, wx)
        temp = state.esp.discretize_temperature(
            raw_temp if raw_temp is not None else 25)
        humid = state.esp.discretize_humidity(
            raw_humid if raw_humid is not None else 50)

        for p in state.config["plants"]:
            need = "yes" if p == req.plant_type else "no"
            insert_record(
                plant_type=p,
                soil_moisture=soil,
                air_temperature=temp,
                air_humidity=humid,
                cloud_cover=wx["cloud_cover"],
                rain_forecast=wx["rain_forecast"],
                need_water=need,
            )

        if status.get("water_low_alert") == "on":
            logger.warning("Water low alert — blocked watering for %s", req.plant_type)
            log_event("command", f"Manual watering blocked: {cfg['display_name']}",
                      details=f"reason=water_low_alert",
                      level="warn")
            raise HTTPException(
                503,
                f"Water level low — blocked. Use force=true to override."
            )

        dose_ml = req.dose_ml if req.dose_ml is not None else cfg.get("min_dose_ml", 115.0)
        dose_ml = max(0.0, min(dose_ml, cfg.get("max_dose_ml", 670.0)))
        flow_rate = float(state.config.get("flow_rate_ml_per_min", 1380.0))
        dose_seconds = dose_ml * 60.0 / flow_rate
        cistern_capacity = float(state.config.get("cistern_capacity_ml", 30000))

        logger.info("Manual water triggered for %s — %.0fmL (%.2fs)", req.plant_type, dose_ml, dose_seconds)
        log_event("command", f"Manual watering: {cfg['display_name']}",
                  details=(
                      f"target={cfg['esp_target']} dose={dose_ml:.0f}mL ({dose_seconds:.2f}s) "
                      f"cistern={state._cistern_level_ml:.0f}/{cistern_capacity:.0f}mL"
                  ),
                  level="info")
        try:
            state.esp.start_watering(cfg["esp_target"])
            time.sleep(dose_seconds)
        finally:
            state.esp.stop_watering(cfg["esp_target"])

        previous_level = float(state._cistern_level_ml)
        state._cistern_level_ml = max(0.0, previous_level - dose_ml)
        set_cistern_level(state._cistern_level_ml)

        return {"status": "ok", "plant": req.plant_type}

    @app.post(
        "/api/inference/run",
        tags=["Inference"],
        summary="Force a Bayesian inference cycle immediately",
        responses={
            200: {"description": "Inference cycle completed"},
            503: {"description": "Inference failed (ESP unreachable or model error)"},
        },
    )
    def inference_run():
        """Trigger a full inference cycle on demand (same code path as the
        hourly schedule). Returns which plants were watered so the UI can
        confirm the effect without waiting for the next scheduled run.

        In ``notification`` mode nothing is dispensed: the same doses are
        computed, persisted as a notification and reported back with
        ``mode`` so the caller can show the matching message. In ``custom``
        mode ``watered`` and ``proposed`` split the plants per the plan.
        """
        outcome = _inference_cycle(state, source="manual")
        if outcome is None:
            raise HTTPException(
                503, "Inference failed — check server/ESP logs for details"
            )
        watered = outcome["watered"]
        proposed = outcome["proposed"]
        log_event(
            "inference",
            "Manual inference triggered",
            details=(
                f"watered={list(watered.keys())} proposed={list(proposed.keys())} "
                f"mode={state._watering_mode}"
            ),
            level="info",
        )
        return {
            "status": "ok",
            "watered": watered,
            "proposed": proposed,
            "mode": state._watering_mode,
        }

    @app.get(
        "/api/service/config",
        tags=["Service"],
        summary="Full service configuration (paused flag and future keys)",
        responses={200: {"description": "All persisted service_config key/value pairs"}},
    )
    def service_config():
        return {"config": get_all_service_config()}

    def _set_service_paused(paused: bool) -> dict:
        previous = state._service_paused
        state._service_paused = paused
        set_service_config("paused", "1" if paused else "0")
        if paused:
            _unschedule_inference(state)
            logger.info("Service paused — hourly inference stopped")
            log_event("inference", "Service paused",
                      details="manual action via API; hourly inference stopped",
                      level="warn")
        else:
            _schedule_inference(state)
            logger.info("Service resumed — hourly inference rescheduled")
            log_event("inference", "Service resumed",
                      details="manual action via API; hourly inference rescheduled",
                      level="info")
        return {"status": "ok", "paused": paused, "previous": previous}

    @app.post(
        "/api/service/pause",
        tags=["Service"],
        summary="Pause the service: remove the hourly inference job",
        responses={
            200: {"description": "Service paused (idempotent)"},
        },
    )
    def service_pause():
        return _set_service_paused(True)

    @app.post(
        "/api/service/resume",
        tags=["Service"],
        summary="Resume the service: recreate the hourly inference job",
        responses={
            200: {"description": "Service resumed (idempotent)"},
        },
    )
    def service_resume():
        return _set_service_paused(False)

    @app.post(
        "/api/service/watering-mode",
        tags=["Service"],
        summary="Switch between automatic watering and notification-only",
        responses={
            200: {"description": "Mode persisted"},
            422: {"description": "Unknown watering mode"},
        },
    )
    def set_watering_mode(req: WateringModeRequest):
        """Persist the watering mode used by every inference cycle.

        ``automatic`` (default) dispenses water immediately; ``notification``
        only computes the doses and stores a notification for the clients;
        ``custom`` mixes both, following ``plan`` plant by plant.
        """
        if req.plan is not None:
            unknown = set(req.plan) - set((state.config or {}).get("plants", {}))
            if unknown:
                raise HTTPException(
                    422, f"Unknown plant(s): {', '.join(sorted(unknown))}"
                )
        previous = state._watering_mode
        state._watering_mode = req.mode
        set_service_config("watering_mode", req.mode)
        if req.plan is not None:
            state._watering_plan = _full_watering_plan(req.plan)
            set_service_config("watering_plan", json.dumps(state._watering_plan))
        logger.info(
            "Watering mode: %s → %s (plan=%s)",
            previous, req.mode, state._watering_plan or "all automatic",
        )
        log_event(
            "inference",
            "Watering mode changed",
            details=(
                f"mode={req.mode} previous={previous} "
                f"plan={json.dumps(state._watering_plan) if state._watering_plan else 'all automatic'}"
            ),
            level="info",
        )
        return {
            "status": "ok",
            "mode": req.mode,
            "previous": previous,
            "plan": dict(state._watering_plan),
        }

    @app.get(
        "/api/notifications",
        tags=["Notifications"],
        summary="Watering notifications (newest first) + unread badge count",
        responses={200: {"description": "Notification history"}},
    )
    def notifications_list(limit: int = 50):
        return {
            "notifications": list_notifications(limit=limit),
            "unread_count": unread_notifications_count(),
        }

    @app.post(
        "/api/notifications/read-all",
        tags=["Notifications"],
        summary="Mark every notification as read (clears the badge)",
        responses={200: {"description": "Number of rows updated"}},
    )
    def notifications_read_all():
        updated = mark_all_notifications_read()
        return {"status": "ok", "updated": updated, "unread_count": unread_notifications_count()}

    @app.post(
        "/api/notifications/{notification_id}/open",
        tags=["Notifications"],
        summary="Mark one notification as opened (its modal was shown)",
        responses={
            200: {"description": "Notification updated"},
            404: {"description": "Notification not found"},
        },
    )
    def notifications_open(notification_id: int):
        if not mark_notification_opened(notification_id):
            raise HTTPException(404, "Notification not found")
        return {"status": "ok", "id": notification_id, "unread_count": unread_notifications_count()}

    @app.post(
        "/api/notifications/{notification_id}/read",
        tags=["Notifications"],
        summary="Mark one notification as read from the notification centre",
        responses={
            200: {"description": "Notification updated"},
            404: {"description": "Notification not found"},
        },
    )
    def notifications_read(notification_id: int):
        if not mark_notification_read(notification_id):
            raise HTTPException(404, "Notification not found")
        return {"status": "ok", "id": notification_id, "unread_count": unread_notifications_count()}

    # ── Grow light (docs/smart_lighting_implementation.md §4) ────────

    @app.get(
        "/api/lighting/status",
        tags=["Lighting"],
        summary=(
            "Grow-light status: effective profile + source, photoperiod "
            "window, target/current intensity, relay, override, thermal "
            "state and the outdoor suppression flag"
        ),
        responses={200: {"description": "Current lighting decision"}},
    )
    def lighting_status() -> dict:
        return _light_status_payload(state)

    @app.post(
        "/api/lighting/config",
        tags=["Lighting"],
        summary=(
            "Update the lighting config (position indoor/outdoor, profile "
            "mode, photoperiod, thermal thresholds, seasonal windows)"
        ),
        responses={
            200: {"description": "Config persisted and pushed to the ESP"},
            422: {"description": "Invalid payload"},
        },
    )
    def lighting_config_set(req: LightingConfigRequest) -> dict:
        # Partial update: only the fields present in the payload are
        # merged, so the portal can save a single setting (§4.4).
        provided = req.model_fields_set
        simple_fields = (
            "useLocation", "profile_mode", "profile", "photoperiod_start",
            "photoperiod_hours", "ramp_minutes", "temp_derating_start_c",
            "temp_emergency_c", "temp_resume_c", "driver_max_percent",
            "longitude", "tz_longitude",
        )
        updates: dict = {}
        for field in simple_fields:
            if field in provided:
                value = getattr(req, field)
                # An explicit null means "back to the default" for the two
                # enum-ish keys; decide() would otherwise see None.
                if value is None and field == "useLocation":
                    value = "indoor"
                updates[field] = value

        if req.profiles is not None:
            profile_updates: dict = {}
            for name, patch in req.profiles.items():
                values = {f: getattr(patch, f) for f in patch.model_fields_set}
                if not values:
                    continue
                if "intensity_range" in values:
                    rng = values["intensity_range"]
                    if (
                        not isinstance(rng, list)
                        or len(rng) != 2
                        or not (0 <= rng[0] < rng[1] <= 100)
                    ):
                        raise HTTPException(
                            422,
                            "intensity_range must be [min, max] with "
                            "0 <= min < max <= 100",
                        )
                profile_updates[name] = values
            if profile_updates:
                updates["profiles"] = profile_updates

        if req.seasonal_windows is not None:
            for name, month_day in req.seasonal_windows.items():
                if name not in lighting_profiles.PROFILE_NAMES:
                    raise HTTPException(
                        422, f"Unknown profile in seasonal_windows: {name}"
                    )
                if not re.fullmatch(
                    r"(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])", month_day
                ):
                    raise HTTPException(
                        422,
                        f"seasonal_windows[{name}] must be an MM-DD date, "
                        f"got {month_day!r}",
                    )
            updates["seasonal_windows"] = dict(req.seasonal_windows)

        if not updates:
            raise HTTPException(422, "No lighting config field provided")

        previous = _effective_lighting_config()
        state._lighting_config = {**state._lighting_config, **updates}
        set_service_config("lighting_config", json.dumps(state._lighting_config))
        effective = _effective_lighting_config()

        log_event(
            "lighting",
            "Lighting config updated",
            details=", ".join(f"{k}={updates[k]}" for k in sorted(updates)),
            level="info",
        )
        previous_location = previous.get("useLocation") or "indoor"
        new_location = effective.get("useLocation") or "indoor"
        if previous_location != new_location:
            log_event(
                "lighting",
                "Lighting position changed",
                details=(
                    f"{previous_location} → {new_location}"
                    + (
                        " (automatica sospesa)"
                        if new_location == "outdoor"
                        else " (automatica attiva)"
                    )
                ),
                level="info",
            )
            reason = (
                "posizione: outdoor — automatica sospesa"
                if new_location == "outdoor"
                else "posizione: indoor — automatica attiva"
            )
        else:
            reason = "config aggiornata: " + ", ".join(sorted(updates))
        decision = _apply_and_sync(state, reason)
        return {
            "status": "ok",
            "config": effective,
            "autoSuppressed": decision["autoSuppressed"],
            "autoEnabled": decision["autoEnabled"],
            "reason": decision["suppression_reason"],
            "profile": decision["profile"],
            "profile_source": decision["profile_source"],
            "syncPending": state._light_sync_pending,
        }

    @app.post(
        "/api/lighting/override",
        tags=["Lighting"],
        summary=(
            "Manual override: ON/OFF + brightness 0-100 with optional "
            "expiry; works in every position (spec §4.2/§4.5)"
        ),
        responses={
            200: {"description": "Override applied (or cleared) and pushed"},
            422: {"description": "Invalid payload"},
        },
    )
    def lighting_override_set(req: LightingOverrideRequest) -> dict:
        if req.clear:
            _clear_light_override(state)
        else:
            _apply_light_override(
                state, bool(req.on), req.percent, req.expiresAt, "panel"
            )
        payload = _light_status_payload(state)
        payload["status"] = "ok"
        return payload

    @app.get(
        "/api/lighting/history",
        tags=["Lighting"],
        summary="Grow-light history for the charts (ascending)",
        responses={200: {"description": "light_history rows"}},
    )
    def lighting_history(
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 2000,
    ) -> dict:
        rows = get_light_history(
            start_date=start_date, end_date=end_date, limit=limit
        )
        return {
            "history": [
                {
                    "id": row["id"],
                    "timestamp": row["timestamp"],
                    "mode": row["mode"],
                    "profile": row["profile"],
                    "currentPercent": row["current_percent"],
                    "targetPercent": row["target_percent"],
                    "relay": bool(row["relay"]),
                    "state": row["state"],
                    "temperature_c": row["temperature_c"],
                    "reason": row["reason"],
                }
                for row in rows
            ],
            "count": len(rows),
        }

    @app.get(
        "/api/google-home/authorize",
        tags=["Google Home"],
        summary=(
            "OAuth2 authorize endpoint for the Google Smart Home account "
            "linking (single user, no DB): issues a one-shot code and "
            "redirects to the client's redirect_uri"
        ),
        responses={
            200: {"description": "Redirect with authorization code"},
            400: {"description": "invalid_client / unsupported_response_type"},
        },
    )
    def google_home_authorize(
        response_type: str = "",
        client_id: str = "",
        redirect_uri: str = "",
        oauth_state: str = Query(default="", alias="state"),
        scope: str = "",
    ):
        # ``state`` (the OAuth parameter) must not shadow the AppState
        # singleton, hence the aliased query parameter.
        expected_id, _secret = _google_credentials()
        if not expected_id or not _secret:
            raise HTTPException(
                400, "Google Home client credentials are not configured"
            )
        if response_type != "code":
            raise HTTPException(400, "unsupported_response_type")
        if client_id != expected_id:
            raise HTTPException(400, "invalid_client")
        if not redirect_uri:
            raise HTTPException(400, "redirect_uri is required")

        code = secrets.token_urlsafe(32)
        state._google_codes[code] = datetime.utcnow() + timedelta(
            seconds=GOOGLE_CODE_TTL_SECONDS
        )
        from fastapi.responses import RedirectResponse

        separator = "&" if "?" in redirect_uri else "?"
        location = (
            f"{redirect_uri}{separator}code={quote(code)}"
            f"&state={quote(oauth_state)}"
        )
        return RedirectResponse(location, status_code=302)

    @app.post(
        "/api/google-home/token",
        tags=["Google Home"],
        summary=(
            "OAuth2 token endpoint: authorization_code grant (issues the "
            "access + refresh tokens) and refresh_token grant"
        ),
        responses={
            200: {"description": "access_token / refresh_token"},
            400: {"description": "invalid_grant"},
            401: {"description": "invalid_client"},
        },
    )
    async def google_home_token(request: Request):
        form = await request.form()
        expected_id, expected_secret = _google_credentials()
        if not expected_id or not expected_secret:
            raise HTTPException(
                400, "Google Home client credentials are not configured"
            )
        if (
            form.get("client_id") != expected_id
            or form.get("client_secret") != expected_secret
        ):
            raise HTTPException(401, "invalid_client")

        grant_type = form.get("grant_type", "")
        now = datetime.utcnow()
        if grant_type == "authorization_code":
            code = str(form.get("code") or "")
            expires = state._google_codes.pop(code, None)
            if expires is None or now > expires:
                raise HTTPException(400, "invalid_grant")
        elif grant_type == "refresh_token":
            if form.get("refresh_token") != state._google_refresh:
                raise HTTPException(400, "invalid_grant")
        else:
            raise HTTPException(400, "unsupported_grant_type")

        access_token = secrets.token_urlsafe(32)
        state._google_access[access_token] = now + timedelta(
            seconds=GOOGLE_TOKEN_TTL_SECONDS
        )
        if state._google_refresh is None:
            state._google_refresh = secrets.token_urlsafe(32)
            # Persisted so the grant survives restarts/redeploys; without
            # it Google's refresh grant fails with invalid_grant after
            # every deploy and the device goes offline until re-linking.
            set_service_config("google_refresh_token", state._google_refresh)
        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": GOOGLE_TOKEN_TTL_SECONDS,
            "refresh_token": state._google_refresh,
        }

    def _google_credentials() -> tuple[str | None, str | None]:
        """Client credentials from env (test/dev) or config.yaml (§6.1)."""
        cfg = (state.config or {}).get("google_home") or {}
        client_id = os.environ.get("GOOGLE_HOME_CLIENT_ID") or cfg.get("client_id")
        client_secret = (
            os.environ.get("GOOGLE_HOME_CLIENT_SECRET") or cfg.get("client_secret")
        )
        return client_id, client_secret

    def _esp_online() -> bool:
        """True when the last ESP poll is inside the configured threshold
        (spec §6.2/§6.3): beyond it QUERY reports ``online: false``."""
        seen = state._esp_status_updated_at
        if seen is None:
            return False
        esp_cfg = (state.config or {}).get("esp") or {}
        try:
            interval = int(esp_cfg.get("poll_interval") or 120)
        except (TypeError, ValueError):
            interval = 120
        threshold = max(interval, 120)
        return (datetime.utcnow() - seen).total_seconds() <= threshold

    def _google_states() -> dict:
        """QUERY/EXECUTE state block from the server-side cache (§6.2)."""
        cache = state._light_state_cache or {}
        return {
            "on": bool(cache.get("on")),
            "brightness": int(cache.get("brightness") or 0),
            "online": _esp_online(),
        }

    def _google_intent_payload(body: dict) -> tuple[object, dict]:
        """Extract ``(intent, payload)`` from a Smart Home envelope.

        Google's real requests wrap everything in an ``inputs`` array::

            {"requestId": "…", "inputs": [{"intent": "action.devices.SYNC"}]}

        and SYNC/QUERY inputs carry no ``payload`` at all. The flat
        legacy form (``{"intent": …, "payload": …}``) is still accepted
        so direct calls and the existing tests keep working.
        """
        inputs = body.get("inputs")
        source = None
        if isinstance(inputs, list) and inputs and isinstance(inputs[0], dict):
            source = inputs[0]
        if source is None:
            source = body
        intent = source.get("intent")
        payload = source.get("payload")
        if payload is None:
            payload = {}
        return intent, payload

    def _google_request(body, expected_intent: str) -> tuple[str, dict]:
        """Validate the common Smart Home envelope (§6.5): requestId +
        intent must match the endpoint. Returns (requestId, payload)."""
        if not isinstance(body, dict):
            raise HTTPException(400, "Payload must be a JSON object")
        request_id = body.get("requestId")
        if not isinstance(request_id, str) or not request_id:
            raise HTTPException(400, "Missing requestId")
        intent, payload = _google_intent_payload(body)
        if intent != expected_intent:
            raise HTTPException(400, f"Unexpected intent: {intent!r}")
        if not isinstance(payload, dict):
            raise HTTPException(400, "Missing payload")
        return request_id, payload

    def _google_authorize_intent(request: Request) -> None:
        """Bearer tokens are enforced only when a client presents one:
        Google's Smart Home fulfillment does not send our access token on
        intent requests (the account is already linked), so an absent
        header is accepted and documented in API.md."""
        header = request.headers.get("authorization", "")
        if not header:
            return
        if not header.lower().startswith("bearer "):
            raise HTTPException(401, "Malformed Authorization header")
        token = header[7:].strip()
        expires = state._google_access.get(token)
        if expires is None or datetime.utcnow() >= expires:
            raise HTTPException(401, "Invalid or expired access token")

    @app.post(
        "/api/google-home/sync",
        tags=["Google Home"],
        summary="Google Smart Home SYNC: device list (the dimmable 'Sole' light)",
        responses={200: {"description": "SYNC response"}, 400: {"description": "Malformed envelope"}},
    )
    async def google_home_sync(request: Request):
        _google_authorize_intent(request)
        request_id, _payload = _google_request(
            await request.json(), "action.devices.SYNC"
        )
        return {
            "requestId": request_id,
            "payload": {
                "agentUserId": GOOGLE_AGENT_USER_ID,
                "devices": [
                    {
                        "id": GOOGLE_DEVICE_ID,
                        "type": "action.devices.types.LIGHT",
                        "name": {"name": "Sole"},
                        "traits": [
                            "action.devices.traits.OnOff",
                            "action.devices.traits.Brightness",
                        ],
                        "willReportState": False,
                    }
                ],
            },
        }

    @app.post(
        "/api/google-home/query",
        tags=["Google Home"],
        summary="Google Smart Home QUERY: last known state of 'Sole' (§6.2)",
        responses={200: {"description": "QUERY response"}, 400: {"description": "Malformed envelope"}},
    )
    async def google_home_query(request: Request):
        _google_authorize_intent(request)
        request_id, _payload = _google_request(
            await request.json(), "action.devices.QUERY"
        )
        return {
            "requestId": request_id,
            "payload": {
                "commands": [
                    {
                        "ids": [GOOGLE_DEVICE_ID],
                        "status": "SUCCESS",
                        "states": _google_states(),
                    }
                ]
            },
        }

    @app.post(
        "/api/google-home/execute",
        tags=["Google Home"],
        summary=(
            "Google Smart Home EXECUTE: OnOff / BrightnessAbsolute applied "
            "as a manual override with source 'google' (§6.4), then pushed "
            "to the ESP"
        ),
        responses={
            200: {"description": "EXECUTE response with per-device status"},
            400: {"description": "Malformed envelope"},
        },
    )
    async def google_home_execute(request: Request):
        _google_authorize_intent(request)
        request_id, payload = _google_request(
            await request.json(), "action.devices.EXECUTE"
        )
        commands = payload.get("commands")
        if not isinstance(commands, list) or not commands:
            raise HTTPException(400, "payload.commands must be a non-empty list")

        out_commands = []
        for command in commands:
            if not isinstance(command, dict):
                raise HTTPException(400, "Invalid command entry")
            # Request format (docs: action.devices.EXECUTE) targets devices
            # with "devices": [{"id": …}]; "ids" (the RESPONSE shape) is
            # accepted too so legacy/direct payloads keep working.
            ids = command.get("ids")
            if not isinstance(ids, list) or not ids:
                devices = command.get("devices")
                if isinstance(devices, list) and devices:
                    ids = [
                        d.get("id")
                        for d in devices
                        if isinstance(d, dict) and d.get("id")
                    ]
            if not isinstance(ids, list) or not ids:
                raise HTTPException(
                    400, "command device ids must be a non-empty list"
                )
            execution = command.get("execution")
            if not isinstance(execution, list) or not execution:
                raise HTTPException(400, "command.execution must be a non-empty list")

            status = "SUCCESS"
            error_code = None
            for entry in execution:
                if not isinstance(entry, dict):
                    status, error_code = "ERROR", "protocolError"
                    break
                name = entry.get("command")
                params = entry.get("params") or {}
                try:
                    if name == "action.devices.commands.OnOff":
                        if not isinstance(params.get("on"), bool):
                            raise ValueError("on must be a boolean")
                        _apply_light_override(
                            state,
                            on=params["on"],
                            percent=None if params["on"] else 0.0,
                            expires_at=None,
                            source="google",
                        )
                    elif name == "action.devices.commands.BrightnessAbsolute":
                        brightness = params.get("brightness")
                        if (
                            isinstance(brightness, bool)
                            or not isinstance(brightness, (int, float))
                            or not 0 <= brightness <= 100
                        ):
                            raise ValueError("brightness must be 0..100")
                        _apply_light_override(
                            state,
                            on=True,
                            percent=float(brightness),
                            expires_at=None,
                            source="google",
                        )
                    else:
                        status, error_code = "ERROR", "protocolError"
                        break
                except ValueError:
                    status, error_code = "ERROR", "protocolError"
                    break
                except HTTPException:
                    raise
                except Exception:
                    logger.exception("Google Home EXECUTE failed")
                    status, error_code = "ERROR", "commandFailed"
                    break

            # §6.5: the response goes out AFTER the ESP push; a failed push
            # keeps the server state updated but tells Google the device is
            # offline (it retries on the next QUERY/EXECUTE).
            if status == "SUCCESS" and state._light_sync_pending:
                status, error_code = "ERROR", "deviceOffline"

            entry_out = {"ids": ids, "status": status}
            if status == "SUCCESS":
                entry_out["states"] = _google_states()
            else:
                entry_out["errorCode"] = error_code or "commandFailed"
            out_commands.append(entry_out)

        return {"requestId": request_id, "payload": {"commands": out_commands}}

    @app.post(
        "/api/google-home",
        tags=["Google Home"],
        summary=(
            "Single Cloud fulfillment URL: Google posts SYNC, QUERY and "
            "EXECUTE to the same URL, so this dispatcher routes each "
            "request by intent to the dedicated handler"
        ),
        responses={
            200: {"description": "Intent-specific response"},
            400: {"description": "Malformed envelope or unknown intent"},
        },
    )
    async def google_home_fulfillment(request: Request):
        # Google sends every smart-home intent to ONE fulfillment URL, so
        # the URL configured in the Developer Console must point here and
        # not at /execute (which only accepts EXECUTE).
        body = await request.json()
        intent, _ = (
            _google_intent_payload(body)
            if isinstance(body, dict)
            else (None, {})
        )
        if intent == "action.devices.SYNC":
            return await google_home_sync(request)
        if intent == "action.devices.QUERY":
            return await google_home_query(request)
        if intent == "action.devices.EXECUTE":
            return await google_home_execute(request)
        raise HTTPException(400, f"Unexpected intent: {intent!r}")

    @app.get(
        "/api/health",
        tags=["System"],
        summary="Health check",
        responses={200: {"description": "Server is healthy"}},
    )
    def health():
        return {"status": "ok"}

    @app.get(
        "/api/audit-log",
        tags=["System"],
        summary="Audit log of inferences and ESP commands",
        responses={200: {"description": "Audit log entries (newest first)"}},
    )
    def audit_log(
        filter: str | None = None,
        category: str | None = None,
        limit: int = 200,
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        from fastapi import Query
        rows = get_log_entries(
            filter_text=filter,
            category=category,
            limit=limit,
            start_date=start_date,
            end_date=end_date,
        )
        return {
            "entries": [
                {
                    "id": row["id"],
                    "timestamp": row["timestamp"],
                    "category": row["category"],
                    "message": row["message"],
                    "details": row["details"],
                }
                for row in rows
            ],
            "count": len(rows),
            "filter": filter,
            "category": category,
        }

    @app.delete(
        "/api/audit-log",
        tags=["System"],
        summary="Clear audit log entries",
        description=(
            "Deletes all entries matching the optional date range "
            "(start_date / end_date, format YYYY-MM-DD, inclusive). "
            "Without a date range the whole log is cleared."
        ),
    )
    def audit_log_clear(
        start_date: str | None = None,
        end_date: str | None = None,
    ):
        deleted = delete_log_entries(start_date=start_date, end_date=end_date)
        return {"status": "ok", "deleted": deleted}

    @app.get(
        "/api/audit-log/export",
        tags=["System"],
        summary="Download audit log as CSV",
        responses={
            200: {
                "description": "CSV file",
                "content": {"text/csv": {}},
            },
        },
    )
    def audit_log_export(
        filter: str | None = None,
        category: str | None = None,
    ):
        from fastapi.responses import StreamingResponse
        rows = get_log_entries(filter_text=filter, category=category, limit=1_000_000)
        import csv
        import io

        def csv_gen():
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["id", "timestamp", "category", "message", "details"])
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
            for row in rows:
                writer.writerow([
                    row["id"],
                    row["timestamp"],
                    row["category"],
                    row["message"],
                    row["details"] or "",
                ])
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()

        from datetime import datetime
        filename = f"audit_log_{now_local().strftime('%Y%m%d_%H%M%S')}.csv"
        return StreamingResponse(
            csv_gen(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # Buckets for the charts: each maps to an aggregation window in minutes.
    _BUCKETS_MINUTES = {
        "15m": 15,
        "30m": 30,
        "1h": 60,
        "6h": 360,
        "1d": 1440,
    }

    def _bucket_start(iso_ts: str, bucket: str) -> str:
        """Floor an ISO timestamp to the start of its aggregation window.

        Timestamps here carry the local offset (Europe/Rome) for recent rows
        but historical rows are naive, so we drop the tzinfo before flooring
        — walls clicks compare equal regardless of the offset presence. The
        returned key is a naive local ``YYYY-MM-DDTHH:MM:SS``. ``bucket`` not
        in ``_BUCKETS_MINUTES`` returns the input unchanged.
        """
        minutes = _BUCKETS_MINUTES.get(bucket)
        if minutes is None:
            return iso_ts
        dt = datetime.fromisoformat(iso_ts).replace(tzinfo=None)
        if minutes < 60:
            floored = dt.replace(minute=(dt.minute // minutes) * minutes,
                                 second=0, microsecond=0)
        else:
            hours = minutes // 60
            floored = dt.replace(hour=(dt.hour // hours) * hours,
                                 minute=0, second=0, microsecond=0)
        return floored.isoformat()

    @app.get(
        "/api/charts",
        tags=["Charts"],
        summary="Time-series data for the charts view",
        responses={
            200: {"description": "Bucketed raw telemetry + cistern step + watering events"},
        },
    )
    def charts(
        start_date: str | None = None,
        end_date: str | None = None,
        bucket: str = "1h",
        limit: int = 100000,
    ):
        """Return chart series built from the raw sensor history.

        - ``soil_moisture``: per-plant raw % from ``plant_telemetry``
          (recorded since the telemetry feature shipped; older rows do not
          exist because only discretised values were stored before).
        - ``temperature`` / ``humidity``: raw ambient values from
          ``plant_telemetry`` when available, falling back to the raw values
          embedded in the historical ``audit_log`` inference-cycle details
          (``air_temp=..; air_humid=..``) so the charts cover the full log
          history.
        - ``cistern``: step-series from the levels logged on watering,
          refill and low-alert events.
        - ``waterings``: every watering trigger with its dispensed dose.

        ``bucket`` averages the continuous series; the event-driven
        ``cistern``/``waterings`` keep their raw timestamps so the step is
        never dulled.
        """
        telemetry = get_plant_telemetry(start_date=start_date, end_date=end_date)

        # Raw ambient temperature/humidity from live telemetry.
        temp_pts: list[tuple[str, float]] = []
        hum_pts: list[tuple[str, float]] = []
        seen_ts: set[str] = set()
        for row in telemetry:
            ts = row["timestamp"]
            if ts in seen_ts:
                continue
            seen_ts.add(ts)
            if row["air_temperature_c"] is not None:
                temp_pts.append((ts, float(row["air_temperature_c"])))
            if row["air_humidity_pct"] is not None:
                hum_pts.append((ts, float(row["air_humidity_pct"])))

        # Per-plant soil moisture series (raw %).
        soil_pts: dict[str, list[tuple[str, float]]] = {
            plant_name: [] for plant_name in state.config["plants"]
        }
        for row in telemetry:
            plant = row["plant_type"]
            if plant in soil_pts and row["soil_moisture_pct"] is not None:
                soil_pts[plant].append((row["timestamp"], float(row["soil_moisture_pct"])))

        # Historical ambient values + cistern + watering events live in the
        # append-only audit_log, so we read it once and parse in memory.
        hist = get_log_entries(start_date=start_date, end_date=end_date,
                               limit=limit)

        cistern_pts: list[tuple[str, float]] = []
        watering_pts: list[dict] = []

        # Patterns for the details fields written by the server.
        _CISTERN_RE = re.compile(r"cistern=([0-9.]+)/")
        _REFILL_RE = re.compile(r"new_level=([0-9.]+)mL")
        _LOW_RE = re.compile(r"estimated_level=([0-9.]+)mL")
        _DOSE_RE = re.compile(r"dose=([0-9.]+)mL")
        _USED_RE = re.compile(r"used=([0-9.]+)mL")
        _TEMP_RE = re.compile(r"air_temp=(-?[0-9.]+)")
        _HUM_RE = re.compile(r"air_humid=(-?[0-9.]+)")

        known_temp_ts = {ts for ts, _ in temp_pts}
        known_hum_ts = {ts for ts, _ in hum_pts}

        for entry in hist:
            details = entry["details"] or ""
            msg = entry["message"] or ""
            ts = entry["timestamp"]
            category = entry["category"]

            # Historical temperature/humidity from inference detail lines,
            # merged only for instants with no live telemetry yet.
            if category == "inference":
                tm = _TEMP_RE.search(details)
                hm = _HUM_RE.search(details)
                if tm and ts not in known_temp_ts:
                    temp_pts.append((ts, float(tm.group(1))))
                    known_temp_ts.add(ts)
                if hm and ts not in known_hum_ts:
                    hum_pts.append((ts, float(hm.group(1))))
                    known_hum_ts.add(ts)

            # Watering triggers with the dispensed dose (inference + manual).
            if category == "command":
                dm = _DOSE_RE.search(details)
                um = _USED_RE.search(details)
                dose = None
                source = None
                if "Watering triggered" in msg and dm:
                    dose = float(dm.group(1))
                    source = "inference"
                elif "Manual watering" in msg and um:
                    dose = float(um.group(1))
                    source = "manual"
                if dose is not None:
                    plant = _plant_from_message(msg, state.config["plants"])
                    if plant is not None:
                        watering_pts.append({
                            "timestamp": ts,
                            "plant": plant,
                            "dose_ml": dose,
                            "source": source,
                        })

            # Cistern level snapshots: watering events, refill, low alert.
            cm = _CISTERN_RE.search(details)
            if cm and category == "command":
                cistern_pts.append((ts, float(cm.group(1))))
                continue
            rm = _REFILL_RE.search(details)
            if rm and "refilled" in msg:
                cistern_pts.append((ts, float(rm.group(1))))
                continue
            lm = _LOW_RE.search(details)
            if lm and "low alert" in msg:
                cistern_pts.append((ts, float(lm.group(1))))

        def _bucket_avg(points: list[tuple[str, float]]) -> list[dict]:
            """Average (ts, value) points into the requested bucket window."""
            if not points:
                return []
            if bucket not in _BUCKETS_MINUTES:
                return [{"timestamp": ts, "value": round(v, 2)}
                        for ts, v in points]
            agg: dict[str, list[float]] = {}
            for ts, v in points:
                key = _bucket_start(ts, bucket)
                agg.setdefault(key, []).append(v)
            return [{"timestamp": key, "value": round(sum(vs) / len(vs), 2)}
                    for key, vs in sorted(agg.items())]

        cistern_series = [{"timestamp": ts, "value": round(v, 1)}
                          for ts, v in sorted(cistern_pts)]
        watering_series = sorted(watering_pts, key=lambda w: w["timestamp"])

        return {
            "bucket": bucket,
            "start_date": start_date,
            "end_date": end_date,
            "plants": list(state.config["plants"].keys()),
            "soil_moisture": {
                plant: _bucket_avg(soil_pts[plant]) for plant in soil_pts
            },
            "temperature": _bucket_avg(temp_pts),
            "humidity": _bucket_avg(hum_pts),
            "cistern": cistern_series,
            "waterings": watering_series,
        }

    @app.get(
        "/api/plants/status",
        response_model=PlantStatusResponse,
        tags=["Plants"],
        summary="Get plant statuses with probability of need",
        responses={
            200: {"description": "Current status for all plants with evidence breakdown"},
        },
    )
    def get_plant_status():
        try:
            esp_status = state.esp.get_status()
            _capture_esp_status(state, esp_status)
        except Exception:
            esp_status = {}

        raw_soil = _to_float(esp_status.get("soil_moisture")) if esp_status else None
        raw_temp, _temp_source, raw_humid, _humid_source = _resolve_ambient(
            esp_status or {}, state._cached_weather)
        if raw_soil is None:
            raw_soil = 0
        if raw_temp is None:
            raw_temp = 25
        if raw_humid is None:
            raw_humid = 50

        soil = state.esp.discretize_soil_moisture(raw_soil)
        temp = state.esp.discretize_temperature(raw_temp)
        humid = state.esp.discretize_humidity(raw_humid)

        plants = []
        for plant_name in state.config["plants"]:
            sensor_idx = state.config["plants"][plant_name].get("sensor_index", 0)
            raw_sm = esp_status.get(f"soil_moisture_{sensor_idx}") if esp_status else None
            plant_sm = _to_float(raw_sm)
            if plant_sm is None:
                plant_sm = raw_soil
            plant_soil = state.esp.discretize_soil_moisture(
                plant_sm, _plant_soil_thresholds(
                    state.config["plants"][plant_name]))

            with state.lock:
                prob = state.bn.query(
                    plant=plant_name,
                    temperature=temp,
                    humidity=humid,
                    cloud_cover=state._cached_weather["cloud_cover"],
                    soil_moisture=plant_soil,
                    rain_forecast=state._cached_weather["rain_forecast"],
                )

            evidence_nodes = _build_evidence_nodes(plant_soil, temp, humid, state._cached_weather["cloud_cover"], state._cached_weather["rain_forecast"])

            plants.append(PlantStatus(
                plant_id=plant_name,
                probability_of_need=round(prob, 2),
                threshold=state.config["plants"][plant_name].get("threshold", 0.5),
                soil_moisture=plant_sm,
                evidence_nodes=evidence_nodes,
            ))

        return PlantStatusResponse(plants=plants)

    @app.get(
        "/api/weather/status",
        response_model=WeatherResponse,
        tags=["Weather"],
        summary="Get current weather data",
        responses={
            200: {"description": "Current weather conditions"},
        },
    )
    def get_weather_status():
        esp_status: dict = {}

        try:
            esp_status = state.esp.get_status()
            _capture_esp_status(state, esp_status)
        except Exception:
            pass

        raw_temp, temp_source, raw_humid, humid_source = _resolve_ambient(
            esp_status, state._cached_weather)

        return WeatherResponse(
            temperature=raw_temp,
            humidity=raw_humid,
            cloud_cover=state._cached_weather["cloud_cover"],
            rain_forecast=state._cached_weather["rain_forecast"],
            temperature_source=temp_source,
            humidity_source=humid_source,
        )

    @app.get(
        "/api/dashboard",
        response_model=DashboardResponse,
        tags=["Dashboard"],
        summary="Combined ESP + plants + weather in one request",
        responses={200: {"description": "Combined dashboard data"}},
    )
    def get_dashboard():
        esp_status = {}
        pump_on = False
        esp_healthy = False
        try:
            esp_status = state.esp.get_status()
            _capture_esp_status(state, esp_status)
            pump_on = esp_status.get("water_pump") == "on"
            esp_healthy = True
        except Exception:
            pass

        raw_soil_avg = _to_float(esp_status.get("soil_moisture")) if esp_status else 0
        if raw_soil_avg is None:
            raw_soil_avg = 0

        raw_temp, temp_source, raw_humid, humid_source = _resolve_ambient(
            esp_status or {}, state._cached_weather)
        # Keep hard "no data" only when the fallback also came up empty so
        # the BN still has a coherent discrete state to reason about.
        if raw_temp is None:
            raw_temp = 25
        if raw_humid is None:
            raw_humid = 50

        temp = state.esp.discretize_temperature(raw_temp)
        humid = state.esp.discretize_humidity(raw_humid)

        plants = []
        for plant_name in state.config["plants"]:
            sensor_idx = state.config["plants"][plant_name].get("sensor_index", 0)
            raw_sm = esp_status.get(f"soil_moisture_{sensor_idx}") if esp_status else None
            plant_sm = _to_float(raw_sm)
            if plant_sm is None:
                plant_sm = raw_soil_avg
            plant_soil = state.esp.discretize_soil_moisture(
                plant_sm, _plant_soil_thresholds(
                    state.config["plants"][plant_name]))

            with state.lock:
                prob = state.bn.query(
                    plant=plant_name,
                    temperature=temp,
                    humidity=humid,
                    cloud_cover=state._cached_weather["cloud_cover"],
                    soil_moisture=plant_soil,
                    rain_forecast=state._cached_weather["rain_forecast"],
                )
            evidence_nodes = _build_evidence_nodes(
                plant_soil, temp, humid,
                state._cached_weather["cloud_cover"],
                state._cached_weather["rain_forecast"],
            )
            plants.append(PlantStatus(
                plant_id=plant_name,
                probability_of_need=round(prob, 2),
                threshold=state.config["plants"][plant_name].get("threshold", 0.5),
                soil_moisture=plant_sm,
                evidence_nodes=evidence_nodes,
            ))

        return DashboardResponse(
            esp=esp_status,
            esp_healthy=esp_healthy,
            water_low_alert=esp_status.get("water_low_alert") == "on",
            plants=plants,
            weather=WeatherResponse(
                temperature=raw_temp,
                humidity=raw_humid,
                cloud_cover=state._cached_weather["cloud_cover"],
                rain_forecast=state._cached_weather["rain_forecast"],
                temperature_source=temp_source,
                humidity_source=humid_source,
            ),
            pump_on=pump_on,
        )


# ── Background jobs ─────────────────────────────────────────────────


def _inference_cycle(st: AppState, source: str = "scheduled") -> dict | None:
    """Run one full inference cycle and report what it did.

    Returns ``{"watered": {plant: ml}, "proposed": {plant: ml}}``, or ``None``
    when the cycle failed (error is logged). ``watered`` holds the doses that
    were actually dispensed (empty in ``notification`` mode); ``proposed``
    holds the doses that were only reported to the clients. The scheduled job
    ignores the return value; the manual ``/api/inference/run`` endpoint
    relays it to the caller.

    Mode handling:

    - ``automatic`` — everything is watered, nothing is proposed.
    - ``notification`` — dry-run: the very same doses are computed but the ESP
      is never commanded and the cistern is left untouched; all of them are
      proposed and persisted as a notification.
    - ``custom`` — per plant: ``_watering_plan[plant] == "automatic"`` waters,
      ``"notification"`` proposes. A notification is created for the proposed
      subset only.
    """
    try:
        status = st.esp.get_status()
        _capture_esp_status(st, status)
        mode = st._watering_mode
        dry_run = mode == "notification"
        notify_only = (
            {
                plant
                for plant, action in st._watering_plan.items()
                if action == "notification"
            }
            if mode == "custom"
            else set()
        )
        proposed: dict[str, float] = {}
        watered = _run_inference_with_status(
            st,
            status,
            dry_run=dry_run,
            notify_only=notify_only,
            proposed_doses=proposed,
        )
        if proposed:
            notification_id = _create_watering_notification(
                proposed, source, st.config
            )
            if notification_id is not None:
                logger.info(
                    "Watering notification #%d created (%d plants, mode=%s)",
                    notification_id, len(proposed), mode,
                )
        return {"watered": watered, "proposed": proposed}
    except Exception as e:
        tb = traceback.format_exc()
        logger.exception("Inference cycle failed")
        log_event("error", f"Inference cycle failed: {e}", details=tb, level="error")
        return None


def _create_watering_notification(
    doses: dict[str, float], source: str, plants_cfg: dict
) -> int | None:
    """Persist a watering proposal and return the notification id.

    ``doses`` holds the exact mL values the automatic mode would have
    dispensed, so the modal shows the same numbers as a real watering.

    Returns ``None`` when an identical proposal is already in the history:
    the clients have been shown exactly that notification, so re-sending it
    every hour would only be noise. Any change in plants or doses produces a
    different body and therefore a new notification.
    """
    parts = [
        f"{plants_cfg.get(name, {}).get('display_name', name)} {dose:.0f} ml"
        for name, dose in doses.items()
    ]
    total = sum(doses.values())
    title = (
        f"{len(doses)} pianta da innaffiare"
        if len(doses) == 1
        else f"{len(doses)} piante da innaffiare"
    )
    body = f"{', '.join(parts)} — totale {total:.0f} ml"
    if notification_exists_with(title, body):
        logger.info(
            "Watering proposal already reported (%s) — duplicate skipped", body
        )
        return None
    return insert_notification(source=source, doses=doses, title=title, body=body)


# Hard, model-independent floor on watering pulse volume. Any dose the BN
# recommends below this is dropped before the ESP command is sent, so we
# never spin the pump for a dribble that doesn't move the soil needle.
# Lives in api.py (not bayesian_network.py) on purpose: this is a
# hardware-level constraint, not part of the probabilistic model.
# 115 mL ≈ 5 s at 1380 mL/min — the previous floor.
_MIN_DOSE_ML = 115.0


def _watering_allowed(plant_cfg: dict, hour: int, st: AppState | None = None) -> bool:
    """Return True if the plant may be watered at the given hour.

    The allowed hours are configured globally in ``config.yaml`` at the root
    level as ``watering_allowed_hours``. They apply uniformly to every plant
    in the system. Per-plant overrides are no longer supported.

    If neither ``st.config["watering_allowed_hours"]`` nor the per-plant
    field is set, falls back to a sensible default (night/morning/evening,
    excluding 11-16).
    """
    allowed: list[int] | None = None
    if st is not None and st.config is not None:
        allowed = st.config.get("watering_allowed_hours")
    if allowed is None:
        allowed = plant_cfg.get("watering_allowed_hours")  # legacy fallback
    if allowed is None:
        allowed = list(range(0, 11)) + list(range(17, 24))
    return hour in allowed


def _capture_esp_status(st: AppState, status: dict) -> None:
    """Cache the latest ESP payload so ``GET /api/esp/status`` can serve it
    without re-polling the device. The server already reads the ESP for
    inference / manual watering, so we just remember what we saw.
    """
    # Coerce string numerics (the ESP serialises everything as text).
    normalised: dict = {}
    for key, value in status.items():
        if isinstance(value, str):
            try:
                if "." in value:
                    normalised[key] = float(value)
                else:
                    normalised[key] = int(value)
                continue
            except (ValueError, TypeError):
                pass
        normalised[key] = value
    st._esp_status = normalised
    st._esp_status_updated_at = datetime.utcnow()


def _refresh_esp_status(st: AppState, *, force: bool = False,
                        max_age_s: float = 10.0) -> None:
    """Re-read ``GET /status`` so the cached snapshot tracks the real relay.

    The portal switch derives its next command from ``relay``: with a stale
    cache the toggle sends the inverted command and the light appears stuck
    (spec §4.5). Called after every light push — the ESP just changed state
    — and before serving ``/api/lighting/status`` when the snapshot is older
    than ``max_age_s``, because the ESP also moves on its own (anti-chattering
    release up to 120 s after a toggle, thermal derate, photoperiod edge).

    Never raises and never wipes a good snapshot: on failure the previous
    values stay in place and the caller serves them as before.
    """
    if st.esp is None:
        return
    updated = st._esp_status_updated_at
    if (not force and updated is not None
            and (datetime.utcnow() - updated).total_seconds() < max_age_s):
        return
    try:
        status = st.esp.get_status(timeout=3.0)
    except Exception as exc:
        # Offline ESP is a normal condition (spec §6.2): keep the last
        # snapshot, the online/offline flags already key off its timestamp.
        logger.debug("ESP status refresh skipped: %s", exc)
        return
    _capture_esp_status(st, status)


def _run_inference_with_status(
    st: AppState,
    status: dict,
    dry_run: bool = False,
    notify_only: set[str] | None = None,
    proposed_doses: dict[str, float] | None = None,
) -> dict[str, float]:
    """Run inference using a pre-fetched status dict.

    Shared between the scheduled inference cycle and simulations/tests that
    supply their own status snapshot (e.g. a mock ESP).

    Parameters
    ----------
    dry_run:
        When True the cycle computes the doses but never commands the ESP
        and never decrements the cistern — used by the ``notification``
        watering mode, where the user is notified instead of the plants
        being watered.
    notify_only:
        Plant ids that must be reported instead of watered while the rest of
        the cycle waters normally — the ``custom`` mode's per-plant plan.
        Ignored when ``dry_run`` is already True (everything is proposed).
    proposed_doses:
        Optional output dict receiving every proposed dose (both in dry-run
        and for the ``notify_only`` plants), so the caller can build the
        notification without re-deriving the split.

    Returns
    -------
    dict[str, float]
        ``{plant_name: dose_ml}`` for the plants that were *actually* watered
        by THIS inference call (empty in dry-run mode — the proposals go to
        ``proposed_doses``).
        Plants skipped due to the hour-window block, ``will_water=False``,
        or pump-already-on are NOT included.
        The caller (e.g. ``SimulationEngine._step_locked``) uses this dict
        to apply the post-watering soil boost — using ``_last_watered_doses``
        for that is unsafe because it is a persistent dict that survives
        across calls.
    """
    triggered_doses: dict[str, float] = {}
    notify_only = notify_only or set()
    try:
        wx = st.weather.fetch()
        pump_on = status["water_pump"] == "on"

        water_low = status.get("water_low_alert") == "on"
        if water_low and not st._water_low_alert:
            # Off → On: low-alert just triggered. Email the user and log it.
            logger.warning("WATER LOW ALERT DETECTED!")
            cistern_capacity = st.config.get("cistern_capacity_ml", 30000)
            send_email_alert(
                st.config,
                subject="SmartSprinkler: Water Tank Low!",
                body=(
                    "The water tank is running low. Please refill the cistern. "
                    f"Estimated remaining: {st._cistern_level_ml:.0f} mL "
                    f"of {cistern_capacity:.0f} mL capacity."
                ),
            )
            log_event(
                "alert",
                "Water tank low alert triggered",
                details=(
                    f"ESP status: water_low_alert=on, "
                    f"estimated_level={st._cistern_level_ml:.0f}mL, "
                    f"capacity={cistern_capacity:.0f}mL"
                ),
                level="warn",
            )
        elif not water_low and st._water_low_alert:
            # On → Off: cistern has been refilled. We assume it's filled to
            # full capacity (no partial refills — the user said so).
            cistern_capacity = st.config.get("cistern_capacity_ml", 30000)
            previous_level = st._cistern_level_ml
            st._cistern_level_ml = cistern_capacity
            set_cistern_level(cistern_capacity)
            logger.info(
                "Water tank refilled: %.0f mL → %.0f mL",
                previous_level, cistern_capacity,
            )
            log_event(
                "alert",
                "Water tank refilled",
                details=(
                    f"ESP status: water_low_alert=off, "
                    f"previous_level={previous_level:.0f}mL, "
                    f"new_level={cistern_capacity:.0f}mL"
                ),
                level="info",
            )
        st._water_low_alert = water_low

        raw_temp, temp_source, raw_humid, humid_source = _resolve_ambient(status, wx)
        if raw_temp is None:
            raise ValueError(
                f"Inference cycle: invalid air_temperature "
                f"{status.get('air_temperature')!r} and no usable fallback "
                f"(ESP/DHT invalid, web forecast empty)"
            )
        if raw_humid is None:
            raise ValueError(
                f"Inference cycle: invalid air_humidity "
                f"{status.get('air_humidity')!r} and no usable fallback "
                f"(ESP/DHT invalid, web forecast empty)"
            )
        temp = st.esp.discretize_temperature(raw_temp)
        humid = st.esp.discretize_humidity(raw_humid)

        sim_hour = status.get("_sim_hour")
        hour_now = int(sim_hour if sim_hour is not None else now_local().hour) % 24
        status["_hour_now"] = hour_now

        triggered_plants = []
        triggered_doses = {}
        blocked_by_hour = []
        bn_would_water = []
        status["_blocked_by_hour"] = blocked_by_hour
        for plant_name, cfg in st.config["plants"].items():
            sensor_idx = cfg.get("sensor_index", 0)
            raw_sm = status.get(f"soil_moisture_{sensor_idx}")
            plant_sm = _to_float(raw_sm)
            if plant_sm is None:
                plant_sm = _to_float(status.get("soil_moisture"))
            if plant_sm is None:
                plant_sm = 0.0
            soil = st.esp.discretize_soil_moisture(
                plant_sm, _plant_soil_thresholds(cfg))

            # Raw sensor snapshot for the time-series charts. Kept alongside
            # the discretised ``insert_record`` below: the BN consumes the
            # states, the charts consume the raw percentages/°C.
            insert_plant_telemetry(
                plant_type=plant_name,
                soil_moisture_pct=plant_sm,
                air_temperature_c=raw_temp,
                air_humidity_pct=raw_humid,
            )

            logger.info(
                "Inference cycle — %s: soil=%s (raw=%s), temp: %s°C, humidity: %s%%  |  "
                "sky: %s, rain: %s  |  pump: %s  |  hour=%02d",
                cfg["display_name"], soil, plant_sm, status.get("air_temperature"),
                status.get("air_humidity"), wx["cloud_cover"],
                wx["rain_forecast"], status.get("water_pump"), hour_now,
            )

            with st.lock:
                prob, dose_ml = st.bn.query_with_dose(
                    plant=plant_name,
                    temperature=temp,
                    humidity=humid,
                    cloud_cover=wx["cloud_cover"],
                    soil_moisture=soil,
                    rain_forecast=wx["rain_forecast"],
                    soil_value=plant_sm,
                    sim_hour=hour_now,
                )

            # Every plant snapshot is logged to SQLite so the sensor history
            # stays complete regardless of the watering hour window.
            threshold = cfg["threshold"]
            need = "yes" if prob >= threshold else "no"
            if need == "yes":
                bn_would_water.append(plant_name)
            insert_record(
                plant_type=plant_name,
                soil_moisture=soil,
                air_temperature=temp,
                air_humidity=humid,
                cloud_cover=wx["cloud_cover"],
                rain_forecast=wx["rain_forecast"],
                need_water=need,
            )

            if not _watering_allowed(cfg, hour_now, st=st):
                logger.info(
                    "  %s → hour=%02d not in allowed hours, skip (soil=%s)",
                    cfg["display_name"], hour_now, soil,
                )
                blocked_by_hour.append(plant_name)
                continue

            # Hard, model-independent floor on watering volume. Any pulse
            # below this is dropped — tiny dribbles waste pump cycles and
            # don't meaningfully move the soil-moisture needle. Floor is in
            # mL because that's the canonical unit; conversion to seconds
            # happens below.
            if 0 < dose_ml < _MIN_DOSE_ML:
                logger.info(
                    "  %s → dose %.1fmL below _MIN_DOSE_ML=%.0fmL, skip",
                    cfg["display_name"], dose_ml, _MIN_DOSE_ML,
                )
                log_event(
                    "inference",
                    f"Watering skipped (pulse too small): {cfg['display_name']}",
                    details=f"dose={dose_ml:.1f}mL min={_MIN_DOSE_ML}mL prob={prob:.2f}",
                    level="debug",
                )
                st._last_watered_doses.pop(plant_name, None)
                continue
            will_water = dose_ml > 0 and not pump_on

            # Convert mL → seconds at the pump's nominal flow rate so the
            # ESP command sleeps the right amount of time.
            flow_rate = float(st.config.get("flow_rate_ml_per_min", 1380.0))
            dose_seconds = dose_ml * 60.0 / flow_rate if dose_ml > 0 else 0.0

            logger.info(
                "  %s → P=%.2f (thresh=%.2f) dose=%.0fmL (%.2fs)%s",
                cfg["display_name"], prob, threshold, dose_ml, dose_seconds,
                "  ✓ WATERING" if will_water else "",
            )

            if will_water and status.get("water_low_alert") != "on":
                if dry_run or plant_name in notify_only:
                    # Notification mode (or this plant is set to "notification"
                    # in the custom plan): report the exact dose that would
                    # have been dispensed, but never touch the ESP, the
                    # cistern or _last_watered_doses.
                    if proposed_doses is not None:
                        proposed_doses[plant_name] = dose_ml
                    cistern_capacity = st.config.get("cistern_capacity_ml", 30000)
                    log_event(
                        "inference",
                        f"Watering proposed: {cfg['display_name']}",
                        details=(
                            f"target={cfg['esp_target']} dose={dose_ml:.0f}mL ({dose_seconds:.2f}s) "
                            f"prob={prob:.2f} threshold={threshold} hour={hour_now} "
                            f"cistern={st._cistern_level_ml:.0f}/{cistern_capacity:.0f}mL"
                        ),
                        level="info",
                    )
                    triggered_plants.append(plant_name)
                else:
                    st.esp.start_watering(cfg["esp_target"])
                    time.sleep(dose_seconds)
                    st.esp.stop_watering(cfg["esp_target"])
                    st._last_watered_doses[plant_name] = dose_ml
                    triggered_doses[plant_name] = dose_ml
                    # Track cistern water usage. Cap at 0 — the sensor (water_low_alert)
                    # is the source of truth for "tank is empty"; we just keep the
                    # estimate conservative.
                    previous_level = st._cistern_level_ml
                    st._cistern_level_ml = max(0.0, previous_level - dose_ml)
                    set_cistern_level(st._cistern_level_ml)
                    cistern_capacity = st.config.get("cistern_capacity_ml", 30000)
                    if st._cistern_level_ml != previous_level:
                        logger.debug(
                            "Cistern: %.0f → %.0f mL (−%.0f mL for %s)",
                            previous_level, st._cistern_level_ml, dose_ml, cfg["display_name"],
                        )
                    log_event(
                        "command",
                        f"Watering triggered: {cfg['display_name']}",
                        details=(
                            f"target={cfg['esp_target']} dose={dose_ml:.0f}mL ({dose_seconds:.2f}s) "
                            f"prob={prob:.2f} threshold={threshold} hour={hour_now} "
                            f"cistern={st._cistern_level_ml:.0f}/{cistern_capacity:.0f}mL"
                        ),
                        level="debug",
                    )
                    triggered_plants.append(plant_name)
            else:
                st._last_watered_doses.pop(plant_name, None)
                if will_water and status.get("water_low_alert") == "on":
                    logger.info("  Skipped — water low alert active")
                    log_event("inference", f"Watering skipped (low water): {cfg['display_name']}",
                              details=f"prob={prob:.2f} threshold={threshold}",
                              level="warn")

        n_proposed = len(proposed_doses or {})
        # Keep the historical message shape: "(N watered)" for real cycles and
        # "(N proposed)" only when a dry-run actually had something to report;
        # a custom-plan cycle reports both halves.
        if dry_run and n_proposed:
            verb = f"{n_proposed} proposed"
        elif n_proposed:
            verb = f"{len(triggered_doses)} watered, {n_proposed} proposed"
        else:
            verb = f"{len(triggered_doses)} watered"
        details = (f"plants={[c['display_name'] for c in st.config['plants'].values()]}; "
                   f"soil_moisture={status['soil_moisture']}; "
                   f"air_temp={status['air_temperature']}; air_humid={status['air_humidity']}; "
                   f"cloud_cover={wx['cloud_cover']}; rain={wx['rain_forecast']}; "
                   f"hour={hour_now}; watered={triggered_plants}; "
                   f"proposed={list((proposed_doses or {}).keys())}; "
                   f"hour_blocked={blocked_by_hour}; bn_would_water={bn_would_water}; "
                   f"mode={st._watering_mode}")
        log_event("inference",
                  f"Inference cycle completed ({len(triggered_plants)} {verb})",
                  details=details,
                  level="info")
    except Exception as e:
        tb = traceback.format_exc()
        logger.exception("Inference cycle failed")
        log_event("error", f"Inference cycle failed: {e}", details=tb, level="error")
    return triggered_doses