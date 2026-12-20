# SmartSprinkler

Autonomous irrigation system with Bayesian decision-making, ESP32 relay control, and a mobile app for manual override.

## Architecture

```mermaid
graph TB
    subgraph "ESP32 (C++ / PlatformIO)"
        SENSORS["HW-390 soil moisture<br/>DHT22 temp/humidity"]
        PUMP["Water pump relay (GPIO 12)"]
        API_ESP["HTTP API (:80)<br/>GET /status<br/>POST /command"]
    end

    subgraph "Mobile App (Flutter)"
        HOME["Home — Start/Stop irrigation<br/>toggle Bayesian routing"]
        SETTINGS["Settings — ESP URL +<br/>Bayesian server URL"]
    end

    subgraph "BayesianSprinkler (Python / FastAPI)"
        WX["Open-Meteo API<br/>cloud cover + rain forecast"]
        BN["Bayesian Network<br/>EvaporationRisk → NeedWater"]
        DB[("SQLite<br/>sensor_history")]
        API_BS["HTTP API (:8080)<br/>POST /api/plants/manual-water<br/>GET /api/health"]
        WORKER["APScheduler<br/>inference cycle (30 min)"]
        REFINE["refine_weights.py<br/>Bayesian estimation<br/>(cron weekly)"]
    end

    SENSORS --> API_ESP
    API_ESP --> API_BS
    API_ESP --> HOME

    HOME -->|"toggle ON"| API_BS
    HOME -->|"toggle OFF"| API_ESP
    SETTINGS --> HOME

    API_BS -->|reads + waters| API_ESP
    API_BS --> WX
    API_BS --> DB
    WORKER --> API_ESP
    WORKER --> WX
    WORKER --> BN
    WORKER --> DB
    REFINE --> DB
    REFINE -.->|updates| BN
```

## Components

### [`firmware/`](firmware) — ESP32 controller

PlatformIO project running on an ESP32-CAM. Exposes two HTTP servers:

- **Smart Sprinkler API** (Mongoose, port 80):
  - `GET /status` — returns `air_temperature`, `air_humidity`, `soil_moisture`, `water_pump` and the `light` block (relay, applied PWM, clock sync)
  - `POST /command` — accepts `{"action": "START|STOP|DISPENSE_SPECIFIC_AMOUNT", "target": "PLANT_NAME", "amount": <ml>}` and toggles the pump relay on GPIO 12
  - `POST /light` — grow-light command (`{mode, autoEnabled, targetPercent, photoperiodStart, photoperiodEnd, rampMinutes, overrideExpiresAt?}`); the controller applies it with a non-blocking ramp + anti-chattering (≥120 s between relay toggles)
  - `GET /health` — `{"status":"ok", "version":"<FW_VERSION>"}` (auto-incremented per build)
  - `POST /update` — OTA firmware upload (`multipart/form-data`, `update=firmware.bin`)

Grow-light pins live in `firmware/src/esp32/main.cpp` next to `PIN_PUMP_RELAY`: `PIN_LIGHT_RELAY` (GPIO 2, polarity via `RELAY_ACTIVE_LOW`/`WITH_PCB`) and `PIN_LIGHT_VACTROL_PWM` (GPIO 3, LEDC channel 2, inverted — GPIO 3 is UART0 RX, so unplug the USB-TTL adapter while the dimmer runs). GPIO 4 (camera flash LED) is held LOW in `setup()` to keep the flash dark. See the [firmware pinout table](firmware/README.md#pinout).

### [`smartsprinkler_app/`](smartsprinkler_app) — Flutter mobile app

ViewModel-based app with 4 tabs (Dashboard, Camera, Logs, System). It polls the Bayesian server's `/api/dashboard` (the ESP's latest captured snapshot, no direct ESP polling) and lets the user:

- Select a plant from a dropdown
- Start/Stop irrigation via `POST /command` directly to the ESP, **or** route through the Bayesian server (toggle switch)
- Monitor the cistern level, view the audit log (with errors), watch the live ESP camera, and receive water-low notifications
- Receive watering proposals from the server's `notification` mode (in-app dialog when foregrounded, system notification when backgrounded — Android) and see a "Solo notifica" chip on the System tab
- Configure internal (LAN) and external URL pairs per service in Settings — the app auto-switches based on the active Wi-Fi SSID

### [`BayesianSprinkler/`](BayesianSprinkler) — Python Bayesian server

FastAPI server that runs the autonomous decision loop:

- **Bayesian network** with 8 nodes (`AirTemperature`, `AirHumidity`, `CloudCover` → `EvaporationRisk` → `NeedWater` + `SoilMoisture`, `PlantType`, `RainForecast`). Intermediate `EvaporationRisk` node keeps CPTs compact (18 + 72 entries).
- **APScheduler** runs a single background job every `poll_interval` seconds (30 min by default):
  - *Inference cycle* — reads the ESP sensors, fetches weather, logs every plant's BN decision (`need_water=yes/no` per plant) to SQLite, then waters plants that exceed their probability threshold
- **`POST /api/plants/manual-water`** — on-demand endpoint called by the mobile app: snapshots current conditions with `need_water=yes`, then triggers the ESP relay
- **Cistern tracking** — the server tracks the water tank level (`/api/cistern`), deduces refills from the ESP `water_low_alert` sensor, and provides `POST /api/cistern/refill` for manual override
- **Audit log** — every inference, command, and error is logged with a traceback (`/api/audit-log`, `GET`/`DELETE`/CSV export); errors are surfaced in the web UI instead of silently swallowed
- **Watering modes** — `automatic` (waters as usual), `notification` (the cycle computes the same doses but never commands the ESP: a proposal is stored instead) or `custom` (per-plant plan mixing both). Identical proposals are deduplicated **within the same day**, the history is capped at 200 rows, and the badge counts rows that were neither opened nor read (`/api/notifications`, `/api/service/watering-mode`)
- **Grow light** — deterministic 3-profile control (`ADULT_VEGETATIVE` / `FLOWERING_FRUITING` / `OVERWINTERING`) with seasonal rotation, solar-noon photoperiod, soft ramps and thermal derating hysteresis (30/34/29 °C). `useLocation: outdoor` suspends only the scheduled ignition; manual commands and Google Home still work. Exposed at `/api/lighting/{status,config,override,history}` (see [`API.md`](BayesianSprinkler/API.md))
- **Google Home** — Smart Home fulfillment for the dimmable grow light **"Sole"** (`/api/google-home/{sync,query,execute}` + minimal OAuth account linking), so "Ok Google, accendi Sole" becomes a manual override with `source: google`
- **OTA relay** — `POST /api/esp/ota` streams a firmware `.bin` upload on to the ESP's `/update` (with audit logging), and `GET /api/esp/version` relays the installed firmware version read from the ESP `/health` endpoint
- **`refine_weights.py`** — Bayesian parameter estimation with Dirichlet prior, blends expert CPTs with collected data to refine the model over time

## Data flow

```
                    ┌──────────────────────┐
                    │   Mobile App          │
                    │  (manual override)    │
                    └──┬───────────────┬────┘
                       │ toggle OFF    │ toggle ON
                       ▼               ▼
              ┌────────────────┐  ┌──────────────────┐
              │  ESP32 (:80)   │  │ BayesianSprinkler │
              │  GET /status   │  │  (:8080)          │
              │  POST /command │  │  POST /manual-    │
              └────────────────┘  │  water            │
                       ▲          └────────┬─────────┘
                       │                   │
                       │            ┌──────▼──────┐
                       │            │  Open-Meteo  │
                       │            │  (weather)   │
                       │            └─────────────┘
                       │
              ┌────────┴────────┐
              │  SQLite          │
              │  sensor_history  │
              └────────┬────────┘
                       │
              ┌────────▼────────┐
              │  refine_weights │──► updated BN CPTs
              │  (cron weekly)  │
              └─────────────────┘
```

## Grow light & Google Home

The grow light follows the spec in [`docs/smart_lighting_implementation.md`](docs/smart_lighting_implementation.md) (Revision 2):

- **Profiles** — three deterministic states with seasonal rotation (`seasonal_windows` in `config.yaml`, sized for Montecchio Emilia RE): svernamento Nov–feb, crescita mar–mag, fioritura giu–ott. The portal settings panel can pin a profile manually.
- **Position** — `useLocation: outdoor` (portal → Settings → Illuminazione) suspends only the *automatic* ignition: manual commands from the panel and from Google Home keep working.
- **Safety** — boot failsafe (relay OFF), anti-chattering (≥ 120 s between toggles), thermal derating with hysteresis (`temp_derating_start_c` / `temp_emergency_c` / `temp_resume_c`).
- **UI** — dashboard `LightingPanel` (mode selector, intensity gauges, manual dimmer), Illuminazione block in Settings, `Grow light intensity (%)` chart.

### Google Home setup (Actions Console)

1. Create a project in the [Actions Console](https://actions.google.com/) and enable the *Smart Home* action.
2. Run the server with the client credentials:
   ```bash
   export GOOGLE_HOME_CLIENT_ID="…apps.googleusercontent.com"
   export GOOGLE_HOME_CLIENT_SECRET="…"
   uv run bayesian-sprinkler
   ```
3. Expose the server over **HTTPS** — Google rejects plain HTTP fulfillment URLs. With [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/use-cases/tunnel/):
   ```bash
   cloudflared tunnel --url http://localhost:8080
   # → https://<random>.trycloudflare.com
   ```
4. In *Account linking* set:
   - Authorization URL: `https://<tunnel>/api/google-home/authorize`
   - Token URL: `https://<tunnel>/api/google-home/token`
   - Client ID / secret: the same values from step 2
5. Fulfillment URL: `https://<tunnel>/api/google-home` (single URL — the dispatcher routes SYNC/QUERY/EXECUTE by intent).
6. Test: *"Ok Google, accendi Sole"* → manual override on the ESP; *"dimmera Sole al 50 %"*; *"spegni Sole"*.

Full request/response examples live in [`BayesianSprinkler/API.md`](BayesianSprinkler/API.md).

## Testing

```bash
cd BayesianSprinkler
uv sync
uv run pytest          # full suite: BN, API, ESP integration, firmware API contract

cd web_frontend
npm test               # node --test — health-badge reducer + lighting helpers

cd smartsprinkler_app
flutter test           # watering report + water-alert notification service
```

The firmware API contract tests (`tests/test_firmware_api_contract.py`) emulate Mongoose's chunked HTTP send against the exact `/status`, `/health`, and `/command` schemas, so the server client fails loudly if the ESP ever regresses to a truncated/invalid JSON body.

## Quick start

```bash
# Bayesian server
cd BayesianSprinkler
uv sync
uv run bayesian-sprinkler

# Mobile app
cd smartsprinkler_app
flutter run

# Firmware (requires PlatformIO)
cd firmware
pio run --target upload
```

See each component's README for detailed setup instructions.
