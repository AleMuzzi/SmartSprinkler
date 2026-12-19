# Bayesian Sprinkler API Documentation

## Overview

The Bayesian Sprinkler server is a FastAPI application that:
- Queries a Bayesian network to compute plant watering probability
- Logs sensor data to a SQLite database
- Interfaces with an ESP32 controller and Open-Meteo weather API

## Base URL

```
http://<host>:8080
```

Interactive documentation available at:
- **Swagger UI**: `http://<host>:8080/docs`
- **ReDoc**: `http://<host>:8080/redoc`

---

## Endpoints

### `GET /api/plants/status`

Returns the current probability of need for all plants along with weather data and evidence nodes.

**Tags:** `Plants`

**Response** `200 OK`

```json
{
  "weather": {
    "temperature": 25.5,
    "humidity": 60.0,
    "cloud_cover": "clear",
    "rain_forecast": "no"
  },
  "plants": [
    {
      "plant_id": "habanero",
      "probability_of_need": 0.72,
      "evidence_nodes": [
        {"label": "Soil Moisture", "score": 100, "icon": "water_drop"},
        {"label": "Temperature", "score": 70, "icon": "thermostat"},
        {"label": "Humidity", "score": 55, "icon": "air"},
        {"label": "Cloud Cover", "score": 0, "icon": "cloud"},
        {"label": "Rain Forecast", "score": -10, "icon": "cloudy_snowing"}
      ]
    }
  ]
}
```

| Field | Type | Description |
|-------|------|-------------|
| `weather.temperature` | `float \| null` | Current air temperature in °C |
| `weather.humidity` | `float \| null` | Current air humidity in % |
| `weather.cloud_cover` | `string` | `"clear"` \| `"cloudy"` |
| `weather.rain_forecast` | `string` | `"yes"` \| `"no"` |
| `plants[].plant_id` | `string` | Plant identifier (e.g. `"habanero"`) |
| `plants[].probability_of_need` | `float` | Probability from 0.0 to 1.0 |
| `plants[].evidence_nodes[].label` | `string` | Factor label |
| `plants[].evidence_nodes[].score` | `int` | Impact score (-100 to +100) |
| `plants[].evidence_nodes[].icon` | `string` | Icon identifier |

**Evidence Node Score Semantics**

| Icon | Label | +Score Meaning | -Score Meaning |
|------|-------|----------------|---------------|
| `water_drop` | Soil Moisture | Soil is dry, needs water | Soil is wet |
| `thermostat` | Temperature | High evaporation risk | Low temperature |
| `air` | Humidity | Low humidity = high evaporation | High humidity |
| `cloud` | Cloud Cover | Clear sky = more evaporation | Cloudy reduces evaporation |
| `cloudy_snowing` | Rain Forecast | No rain forecast | Rain expected soon |

---

### `POST /api/plants/manual-water`

Triggers manual watering for a specified plant. Logs a sensor snapshot to the database with `need_water=yes` for the target plant and `need_water=no` for all others.

**Tags:** `Plants`

**Request Body**

```json
{
  "plant_type": "habanero"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `plant_type` | `string` | Yes | Plant identifier |

**Responses**

`200 OK`
```json
{
  "status": "ok",
  "plant": "habanero"
}
```

`422 Unprocessable Entity`
```json
{
  "detail": "Unknown plant: invalid_plant"
}
```

`503 Service Unavailable`
```json
{
  "detail": "Water level low — blocked. Use force=true to override."
}
```

---

### `POST /api/inference/run`

Forces one full inference cycle on demand — the same code path as the scheduled job.

**Tags:** `Inference`

**Response** `200 OK`

```json
{
  "status": "ok",
  "watered": {},
  "proposed": {"habanero": 138.0, "naga_morich": 121.0},
  "mode": "notification"
}
```

| Field | Type | Description |
|-------|------|-------------|
| `watered` | `object` | `{plant_id: dose_ml}` actually dispensed by this cycle |
| `proposed` | `object` | `{plant_id: dose_ml}` reported to the clients instead of being dispensed (empty in `automatic` mode, all of them in `notification` mode, the "notification" half of the plan in `custom` mode) |
| `mode` | `string` | `"automatic"` \| `"notification"` \| `"custom"` — current watering mode |

`503 Service Unavailable` when the cycle fails (ESP unreachable or model error).

---

### `GET /api/service/config`

Returns every persisted `service_config` key/value pair (`paused`, `watering_mode`, …).

**Tags:** `Service`

**Response** `200 OK`
```json
{"config": {"paused": "0", "watering_mode": "custom", "watering_plan": "{\"habanero\": \"automatic\", \"naga_morich\": \"notification\"}"}}
```

`watering_plan` is a JSON string (`{plant_id: "automatic"|"notification"}`) and only exists once a `custom` plan has been saved.

---

### `POST /api/service/pause` · `POST /api/service/resume`

Pause/resume the hourly inference job (idempotent).

**Tags:** `Service`

**Response** `200 OK`
```json
{"status": "ok", "paused": true, "previous": false}
```

---

### `POST /api/service/watering-mode`

Switches between the two watering modes. Persisted in `service_config`, so it survives restarts and is visible to every client through `GET /api/service/config`.

**Tags:** `Service`

**Request Body**

```json
{"mode": "notification"}
```

| Value | Behaviour |
|-------|-----------|
| `automatic` (default) | The inference cycle dispenses water through the ESP as usual and creates **no** notification |
| `notification` | Dry-run: the exact same doses are computed, **no** ESP command is sent and the cistern is untouched — a notification carrying the doses is stored instead. The `water_low_alert` gate and the watering-hour window stay active |
| `custom` | Per-plant mix: the plants whose plan entry is `automatic` are watered, the ones marked `notification` are reported. Send the plan alongside the mode |

**Per-plant plan** (`custom` only)

```json
{"mode": "custom", "plan": {"habanero": "automatic", "naga_morich": "notification"}}
```

| Field | Type | Description |
|-------|------|-------------|
| `plan` | `object` | `{plant_id: "automatic" \| "notification"}`. Plants missing from the plan default to `automatic`; unknown plant ids → `422`. Omit it to keep the previously stored plan |

The plan is persisted in `service_config.watering_plan` (JSON) and returned in the response as `plan`, expanded to every configured plant.

**Responses**

`200 OK`
```json
{"status": "ok", "mode": "custom", "previous": "automatic", "plan": {"habanero": "automatic", "naga_morich": "notification"}}
```

`422 Unprocessable Entity` for an unknown mode or an unknown plant id in `plan`.

---

### `GET /api/notifications`

Watering notification history, newest first, plus the unread badge count.

**Tags:** `Notifications`

**Query:** `limit` (default `50`, max 200 rows kept in total — older rows are dropped)

**Response** `200 OK`

```json
{
  "notifications": [
    {
      "id": 7,
      "source": "manual",
      "title": "2 piante da innaffiare",
      "body": "Habanero 138 ml, Naga Morich 121 ml — totale 259 ml",
      "doses": {"habanero": 138.0, "naga_morich": 121.0},
      "created_at": "2026-06-10T14:04:12+00:00",
      "opened_at": null,
      "read_at": null,
      "unread": true
    }
  ],
  "unread_count": 1
}
```

`unread` is `true` only when the row has been neither opened (modal shown) nor read (seen in the notification centre) — that is exactly what drives the bell badge.

**Dedup:** the hourly cycle recomputes the same doses while the soil stays dry; a proposal whose `title`+`body` already exists **on the same day** is **not** inserted again, so clients are never notified twice about the same proposal. The check is scoped to the current local day: the identical proposal on a new day is news again and **is** sent. Any change in plants or doses produces a different body and therefore a new notification.

---

### `POST /api/notifications/{notification_id}/open`

Marks one notification as opened (its modal was shown). Idempotent; clears the badge when it was the last unread one.

**Tags:** `Notifications`

**Response** `200 OK`
```json
{"status": "ok", "id": 7, "unread_count": 0}
```

`404` when the id is unknown.

---

### `POST /api/notifications/{notification_id}/read`

Marks one notification as read from the notification centre (same badge rule as `/open`).

**Tags:** `Notifications`

**Response** `200 OK`
```json
{"status": "ok", "id": 7, "unread_count": 0}
```

---

### `POST /api/notifications/read-all`

Marks every notification as read — used by "mark all as read".

**Tags:** `Notifications`

**Response** `200 OK`
```json
{"status": "ok", "updated": 12, "unread_count": 0}
```

---

### `GET /api/lighting/status`

Live grow-light decision (spec `docs/smart_lighting_implementation.md` §4.5). Recomputed on every call from the effective config, the current time, the ambient temperature and any active override — it never waits for the scheduler.

**Tags:** `Lighting`

**Response** `200 OK`

```json
{
  "mode": "auto",
  "state": "active",
  "decision": "Accesa — fotoperiodo",
  "profile": "FLOWERING_FRUITING",
  "profile_label": "Fioritura e frutti",
  "profile_mode": "auto",
  "profile_source": "seasonal_rotation",
  "next_switch_at": "2026-11-01T00:00:00",
  "useLocation": "indoor",
  "autoSuppressed": false,
  "reason": null,
  "autoEnabled": true,
  "photoperiod_start": "08:12",
  "photoperiod_end": "23:12",
  "inPhotoperiod": true,
  "basePercent": 95,
  "targetPercent": 95,
  "thermalState": "normal",
  "emergencyActive": false,
  "temperature_c": 27.4,
  "rampMinutes": 20,
  "relay": true,
  "currentPercent": 95,
  "pwm": 0,
  "timeSynced": true,
  "override": null,
  "syncPending": false,
  "config": {"useLocation": "indoor", "profile_mode": "auto"}
}
```

| Field | Description |
|-------|-------------|
| `mode` / `state` | Effective mode (`auto` \| `manual` \| `off`) and machine state (`active`, `off`, `override`, `suspended`, `thermal_throttle`, `emergency_off`) |
| `profile_source` | `seasonal_rotation`, `config` (manual profile from settings) or `manual` (panel/Google override in charge) |
| `next_switch_at` | Local datetime of the next seasonal rotation (`null` unless `profile_mode: auto`) |
| `autoSuppressed` | `true` when `useLocation: outdoor` — only the **automatic** side is suspended; manual commands and Google Home still work |
| `photoperiod_start` / `photoperiod_end` | Effective window for today (solar-noon centred unless `photoperiod_start` is set; wraps midnight) |
| `relay` / `currentPercent` / `pwm` | What the ESP last reported about the physical light (falls back to the computed target when the ESP has no `light` block yet) |
| `override` | `{source, on, percent, expiresAt}` or `null` |
| `syncPending` | The config was saved server-side but the last `POST /light` to the ESP failed — retried on the next cycle |
| `config` | Effective lighting config (the settings form is pre-filled from it) |

---

### `POST /api/lighting/config`

Partial update of the lighting config (§4.4). Only the fields present in the payload are merged over the current config, so the portal can save a single block. Persisted in `service_config` and pushed to the ESP on the next cycle (`syncPending` flags a failed push).

**Tags:** `Lighting`

**Request Body** (all fields optional — send only what changed)

```json
{
  "useLocation": "indoor",
  "profile_mode": "manual",
  "profile": "FLOWERING_FRUITING",
  "photoperiod_start": "08:30",
  "photoperiod_hours": 15,
  "ramp_minutes": 20,
  "temp_derating_start_c": 30,
  "temp_emergency_c": 34,
  "temp_resume_c": 29,
  "driver_max_percent": 100
}
```

| Field | Constraints |
|-------|-------------|
| `useLocation` | `indoor` \| `outdoor` — `outdoor` sets `autoSuppressed: true` and stops only the scheduled ignition |
| `profile_mode` | `auto` (seasonal rotation) \| `manual` |
| `profile` | `ADULT_VEGETATIVE` \| `FLOWERING_FRUITING` \| `OVERWINTERING` — required when `profile_mode: manual` |
| `photoperiod_start` | `HH:MM` (`00:00`–`23:59`); empty/omitted = solar noon |
| `photoperiod_hours` | 1–24 · `ramp_minutes` 1–240 |
| `temp_*_c` | Thermal hysteresis, must stay ordered: `temp_resume_c` < `temp_derating_start_c` < `temp_emergency_c` |
| `seasonal_windows` | `{profile: "MM-DD"}` rotation start dates; `profiles` patches per-profile photoperiod/intensity |

**Responses:** `200 OK` → the same body as `GET /api/lighting/status`; `422` on invalid values (unknown enum, bad `HH:MM`, out-of-range numbers, unordered thresholds).

---

### `POST /api/lighting/override`

Manual override from the portal panel (§4.5) or Google Home (§6.4). Overrides win over the automatic intent but **never** over thermal protection, and they are accepted even when `useLocation: outdoor`.

**Tags:** `Lighting`

**Request Body**

```json
{"clear": false, "on": true, "percent": 60, "expiresAt": "2026-06-01T18:00:00"}
```

| Field | Description |
|-------|-------------|
| `clear` | `true` → drop the override and return to the automatic behaviour |
| `on` | Required unless `clear`; `false` forces `percent: 0` |
| `percent` | 0–100 brightness (defaults to the last known level when omitted on `on: true`) |
| `expiresAt` | Optional ISO datetime: on expiry the light falls back to the previous mode (naive values are local time) |

**Response** `200 OK` → the updated `GET /api/lighting/status` payload. `422` when `on` is missing and `clear` is not set.

---

### `GET /api/lighting/history`

Grow-light history, ascending, scoped to a date range — the source for the "Grow light intensity (%)" chart.

**Tags:** `Lighting`

**Query:** `start_date`, `end_date` (`YYYY-MM-DD`), `limit` (default `2000`)

**Response** `200 OK`

```json
{"history": [{"id": 12, "timestamp": "2026-06-01 12:00:00", "mode": "auto", "profile": "FLOWERING_FRUITING", "currentPercent": 95, "targetPercent": 95, "relay": true, "state": "active", "temperature_c": 27.4, "reason": "…"}]}
```

---

### `POST /api/google-home` (dispatcher) · `POST /api/google-home/sync` · `POST /api/google-home/query` · `POST /api/google-home/execute`

Google Smart Home fulfillment (§6). One dimmable device — **"Sole"** (`action.devices.types.LIGHT`, traits `OnOff` + `Brightness`), `agentUserId: smartsprinkler-user`.

> **Cloud fulfillment URL → `POST /api/google-home`.** Google posts *every* intent (SYNC, QUERY, EXECUTE) to a single fulfillment URL; the dispatcher routes by `intent` to the dedicated handler below. The three per-intent endpoints stay available for direct calls and tests.

**Tags:** `Google Home`

All three take the standard Google envelope:

```json
{"requestId": "abc123", "intent": "action.devices.EXECUTE", "payload": {"commands": [{"ids": ["sole"], "execution": [{"command": "action.devices.commands.OnOff", "params": {"on": true}}]}]}}
```

| Intent | Behaviour |
|--------|-----------|
| `SYNC` | Returns the device list; `willReportState: false` (state comes from the next QUERY — prototype, no HomeGraph) |
| `QUERY` | Last known state from the server-side cache: `{on, brightness, online}`; `online` follows the last ESP poll (stale beyond `max(esp.poll_interval, 120 s)` → `false`) |
| `EXECUTE` | `OnOff` / `BrightnessAbsolute` (0–100) → manual override with `source: "google"`, pushed to the ESP via `POST /light`. A failed push answers `deviceOffline` while keeping the server state (retried next cycle); unknown commands / bad params → `protocolError` |

Notes: `useLocation: outdoor` never blocks Google (§6.4). Envelope errors (missing `requestId`, wrong intent, empty `commands`) → `400`. If an `Authorization: Bearer <token>` header is present it must be a valid, unexpired access token (`401` otherwise); Google's fulfillment does not send it, so an absent header is accepted.

**OAuth account linking (§6.3)** — single user, no user table: codes/access tokens in memory (120 s / 1 h), refresh token persisted in `service_config` so a redeploy keeps Google's grant valid:

1. **Configure credentials** — set the `GOOGLE_HOME_CLIENT_ID` / `GOOGLE_HOME_CLIENT_SECRET` env vars (or `google_home.client_id/client_secret` in `config.yaml`). Without them every endpoint answers `400`.
2. **Authorize** — the Actions Console "Account linking" section points at:
   `GET /api/google-home/authorize?response_type=code&client_id=…&redirect_uri=…&state=…`
   → `302` redirect to `redirect_uri?code=<one-shot code>&state=…` (codes expire after 120 s, single use). `400` on `unsupported_response_type` / unknown `client_id`.
3. **Token** — `POST /api/google-home/token` (form-encoded):
   `grant_type=authorization_code` + `code` + `client_id` + `client_secret` → `{access_token, token_type: "Bearer", expires_in: 3600, refresh_token}`;
   `grant_type=refresh_token` → a new access token (same refresh token). Wrong client secret → `401`; expired/used code → `400 invalid_grant`.
4. **Test** — in Actions Console *Test*: "Ok Google, accendi Sole" → override `source: google` → `POST /light`; "dimmera Sole al 50 %" → `brightness: 50`; "spegni Sole" → `on: false` in QUERY.

> The fulfillment URL must be reachable over **HTTPS** from Google — use a `cloudflared` tunnel (see the repo README) or another reverse proxy; `http://` endpoints are rejected by the console.

---

### `GET /api/health`

Health check endpoint.

**Tags:** `System`

**Response** `200 OK`
```json
{
  "status": "ok"
}
```

---

## Internal Data Flow

### Sensor Discretization

Raw sensor values from the ESP32 are discretized before inference:

| Sensor | Raw Range | Discretized State |
|--------|----------|-------------------|
| Soil Moisture | ≤35 | `"dry"` |
| Soil Moisture | 36–65 | `"moist"` |
| Soil Moisture | >65 | `"wet"` |
| Temperature | ≤16°C | `"low"` |
| Temperature | 17–29°C | `"medium"` |
| Temperature | >29°C | `"high"` |
| Humidity | ≤45% | `"low"` |
| Humidity | 46–70% | `"medium"` |
| Humidity | >70% | `"high"` |

### Bayesian Network Structure

```
AirTemperature ──┐
AirHumidity   ───┼──→ EvaporationRisk ──→
CloudCover    ──┘                      │
                                     │   ┌──→ NeedWater
                                     │   │
SoilMoisture ─────────────────────────┤   │
                                     │   │
PlantType ────────────────────────────┴──→┘
                                     │
RainForecast ────────────────────────────→┘
```

### Evidence Computation

Evidence node scores are derived from discretized sensor states:

| Factor | State → Score |
|--------|---------------|
| Soil Moisture | `"dry"` → +100, `"moist"` → +30, `"wet"` → 0 |
| Temperature | `"high"` → +80, `"medium"` → +40, `"low"` → 0 |
| Humidity | `"low"` → +60, `"medium"` → +30, `"high"` → 0 |
| Cloud Cover | `"clear"` → +50, `"cloudy"` → 0 |
| Rain Forecast | `"no"` → +20, `"yes"` → -60 |

---

## Database Schema

**Table: `sensor_history`**

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER | Primary key, autoincrement |
| `timestamp` | TEXT | ISO 8601 datetime |
| `plant_type` | TEXT | Plant identifier |
| `soil_moisture` | TEXT | `"dry"` \| `"moist"` \| `"wet"` |
| `air_temperature` | TEXT | `"low"` \| `"medium"` \| `"high"` |
| `air_humidity` | TEXT | `"low"` \| `"medium"` \| `"high"` |
| `cloud_cover` | TEXT | `"clear"` \| `"cloudy"` |
| `rain_forecast` | TEXT | `"yes"` \| `"no"` |
| `need_water` | TEXT | `"yes"` \| `"no"` |

**Table: `notifications`**

Watering proposals produced in `notification` mode (history capped at 200 rows).

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER | Primary key, autoincrement |
| `source` | TEXT | `"manual"` (POST /api/inference/run) \| `"scheduled"` (hourly job) |
| `doses` | TEXT | JSON `{plant_id: dose_ml}` |
| `title` | TEXT | e.g. `"2 piante da innaffiare"` |
| `body` | TEXT | e.g. `"Habanero 138 ml, Naga Morich 121 ml — totale 259 ml"` |
| `created_at` | TEXT | ISO 8601 datetime |
| `opened_at` | TEXT \| NULL | Set when a client shows the report modal |
| `read_at` | TEXT \| NULL | Set when the row is read in the notification centre |

---

## Plant Configuration

Each plant is defined in `config.yaml` under `plants`:

```yaml
plants:
  habanero:
    display_name: "Habanero"
    esp_target: "habanero_pump"
    threshold: 0.65
    base_need: 0.60
    watering_duration: 15
  naga_morich:
    display_name: "Naga Morich"
    esp_target: "naga_pump"
    threshold: 0.65
    base_need: 0.55
    watering_duration: 18
```

| Field | Type | Description |
|-------|------|-------------|
| `display_name` | `string` | Human-readable name |
| `esp_target` | `string` | ESP32 pump target identifier |
| `threshold` | `float` | Probability threshold to trigger watering (0.0–1.0) |
| `base_need` | `float` | Base prior probability of needing water (0.0–1.0) |
| `watering_duration` | `int` | Duration in seconds |

---

## Background Jobs

### Inference Cycle

Runs on the configured `esp.poll_interval` (default 1800s / 30 minutes). This is the only job that touches the ESP — no separate hourly poll:

1. Fetches ESP32 `/status`
2. Fetches weather data
3. Computes P(NeedWater=yes) for each plant and logs every snapshot (`need_water=yes/no`) to SQLite — plants outside the watering hour window are still logged
4. Triggers watering if probability > threshold and pump is not already running (respecting the hour window)

**Notification mode** (`service_config.watering_mode = "notification"`) makes step 4 a dry-run: the doses are computed exactly as before but no `POST /command` reaches the ESP and the cistern estimate is untouched; instead a row is written to `notifications` (skipped when an identical proposal is already in the history *for today*). The `water_low_alert` gate and the hour window are still evaluated, so a refill is proposed exactly when watering would have happened.

**Custom mode** (`= "custom"`) splits step 4 per plant using `service_config.watering_plan`: entries marked `automatic` go through the ESP as usual, entries marked `notification` are proposed and reported instead — a single notification carries the proposed subset.
