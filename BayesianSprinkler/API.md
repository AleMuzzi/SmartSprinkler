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
