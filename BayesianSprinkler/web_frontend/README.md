# SmartSprinkler — Web Frontend

React-based web dashboard for monitoring and controlling the SmartSprinkler irrigation system. Runs in any modern browser with no native app installation required.

## Quick start

```bash
npm install
npm run dev       # http://localhost:3000
npm run build     # production build → dist/
```

Or with Docker:

```bash
docker compose up web-frontend
# → http://localhost:3000
```

## Features

### Dashboard tab
- **Telemetry**: Live ESP32 sensor readings (air temperature, humidity, soil moisture, pump status, rotary position, water level alert) auto-polled every 10s
- **Weather context**: Cloud cover % and rain forecast from Open-Meteo (via Bayesian server)
- **Bayesian insights**: Per-plant `probability_of_need` (0–1 scale) displayed as color-coded progress bars

### Control tab
- **Plant selector**: 4 plant cards (Habanero, Naga Morich, Carolina Reaper, Rosmarino)
- **Routing mode toggle**:
  - **Direct ESP**: sends `POST /command` to ESP32 directly
  - **Via Bayesian**: sends `POST /api/plants/manual-water` to log event + water
- **Amount presets**: 100ml / 250ml / 500ml / 1000ml or continuous watering (for Direct ESP mode)
- **Start / Stop** buttons with loading spinners to prevent double-triggers

### Simulation tab
- Interactive simulation of the Bayesian inference cycle over user-defined weather/soil scenarios, showing per-plant watering decisions without touching the hardware

### Camera tab
- Live stream from the ESP32-CAM (`{espUrl}:81/stream`)

### Logs tab
- **Audit log** viewer: error-count banner, *View errors* filter button, expandable rows with full details/tracebacks, error rows highlighted

### Settings tab
- **ESP32 URL**: e.g. `http://192.168.1.50:80`
- **Bayesian Server URL**: e.g. `http://192.168.1.7:8080`
- **Polling interval**: in ms (default 2000ms)
- **Watering mode**: `automatic` / `notification` / `custom` switch (`POST /api/service/watering-mode`); in `custom` a per-plant matrix (Automatica / Notifica) is shown and saved as the `plan`. Persisted on the server first, then mirrored to `localStorage` (rolls back to the server value if the call fails)
- All settings persisted to browser `localStorage`

### Notifications
- **Bell** in the header shows the unread count from `GET /api/notifications` (a notification counts as unread until it is opened *and* read); the **Server** badge next to it turns red only when `/api/dashboard` fails
- **Watering report modal**: clicking a bell entry (or the toast of a new proposal) opens an informative-only modal listing plant-by-plant doses in mL plus the total — no "run now" action
- **Browser Notification API**: a system notification is raised for proposals arriving while the tab is in the background; clicking it focuses the tab and opens the report
- **Notification centre**: the bell dropdown is the full history with per-row "read" and a "mark all as read" action (portal only — the mobile app only receives notifications)
- Polls every 30 s via `useNotifications`; `automatic` mode behaviour is unchanged

## Tech stack

| Layer | Choice |
|---|---|
| Framework | React 18 + Vite 6 |
| Styling | Tailwind CSS 3 |
| HTTP | Native Fetch API with 5s timeout |
| State | React hooks (`useState`, `useEffect`, `useCallback`) |
| Persistence | Browser `localStorage` |
| Container | nginx:alpine (multi-stage build) |

## CORS

The Bayesian server (`FastAPI`) has `CORSMiddleware(allow_origins=["*"])` enabled so the browser can call it directly. The ESP32 Mongoose server also permits cross-origin simple requests by default.

## API mapping

| Action | Endpoint | Method | Payload |
|---|---|---|---|
| Poll ESP status | `{espUrl}/status` | GET | — |
| ESP health check | `{espUrl}/health` | GET | — |
| Send ESP command | `{espUrl}/command` | POST | `{"action": "START\|STOP\|DISPENSE_SPECIFIC_AMOUNT", "target": "PLANT", "amount"?: ml}` |
| Poll plant probabilities | `{bayesianUrl}/api/plants/status` | GET | — |
| Poll weather | `{bayesianUrl}/api/weather/status` | GET | — |
| Combined dashboard | `{bayesianUrl}/api/dashboard` | GET | — |
| Bayesian health | `{bayesianUrl}/api/health` | GET | — |
| Log manual water event | `{bayesianUrl}/api/plants/manual-water` | POST | `{"plant_type": "habanero\|..."}` |
| Cistern status | `{bayesianUrl}/api/cistern` | GET | — |
| Refill cistern | `{bayesianUrl}/api/cistern/refill` | POST | — |
| Audit log | `{bayesianUrl}/api/audit-log` | GET | `?filter=&category=&limit=` |
| Export audit log | `{bayesianUrl}/api/audit-log/export` | GET | — |
| Firmware version (relay) | `{bayesianUrl}/api/esp/version` | GET | — |
| Upload firmware (relay) | `{bayesianUrl}/api/esp/ota` | POST | `multipart` file `.bin` |
| Run inference now | `{bayesianUrl}/api/inference/run` | POST | — → `{status, watered, proposed, mode}` |
| Watering mode + plan | `{bayesianUrl}/api/service/watering-mode` | POST | `{"mode": "automatic\|notification\|custom", "plan"?: {plant: "automatic\|notification"}}` |
| Service config | `{bayesianUrl}/api/service/config` | GET | — → `{config: {paused, watering_mode, watering_plan, …}}` |
| Notification list | `{bayesianUrl}/api/notifications` | GET | `?limit=` → `{notifications, unread_count}` |
| Mark opened (modal shown) | `{bayesianUrl}/api/notifications/{id}/open` | POST | — |
| Mark read (centre) | `{bayesianUrl}/api/notifications/{id}/read` | POST | — |
| Mark all read | `{bayesianUrl}/api/notifications/read-all` | POST | — |

## Tests

```bash
npm test     # vitest — health-badge reducer (services/health.js)
npm run build
```