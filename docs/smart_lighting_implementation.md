# Feature: Smart Grow Light Control (Relay + Vactrol) — Istruzioni di implementazione

**Branch:** `feature/smart-lighting` (staccato da `feature/watering-notifications` @ `e0d81dc`)
**Obiettivo:** controllo automatizzato dell'illuminazione indoor (Habanero, Naga Morich, Carolina Reaper, aromatiche) su tre layer + integrazione vocale:
1. **Firmware (ESP32-CAM, PlatformIO):** ON/OFF tramite modulo relè esterno (220V AC) + regolazione continua intensità tramite Vactrol (LED optoisolatore + LDR).
2. **Backend (profili di crescita + rotazione stagionale):** target luminoso giornaliero da **profilo di crescita a 3 stati** selezionabile da config/frontend, con rotazione automatica in base alla stagione (piante di peperoncino a Montecchio Emilia, RE) e derating termico. **Vincolo outdoor:** con `useLocation: 'outdoor'` (impostazione già presente nel repo) si disabilitano **solo** le accensioni/modulazioni automatiche — comandi manuali e Google Home restano sempre disponibili (§4.2).
3. **Frontend web:** stato lampada, intensità (%), modalità (Automatica/Manuale/Override), storico, configurazione profilo di crescita, fotoperiodo e soglie.
4. **Google Home:** controllo vocale della luce dimmerabile **"Sole"** — accendi, spegni, dimmera (0–100 %) — tramite Smart Home Action sul backend (Fase 5).

> **Nota di revisione:** la versione originale di questo documento è stata scritta senza visione del progetto. Questa revisione la allinea a stack, path, protocolli, pattern e vincoli reali del repo (stato al momento della scrittura: baseline `pytest 168` ✅ · `vitest 6/6` + `build` ✅ · `flutter test 62` / `analyze 14 preesistenti` ✅ · `pio run/test` firmware).
>
> **Revisione 2 (profili di crescita):** al posto della rete Bayesiana dedicata alla pianta (`LightingBN`) viene introdotto un **parametro di configurazione manuale/profilo** a 3 stati chiari (`ADULT_VEGETATIVE`, `FLOWERING_FRUITING`, `OVERWINTERING`), con rotazione automatica in base alla stagione per Capsicum a Montecchio Emilia (RE). Con `useLocation: 'outdoor'` (impostazione **già presente** nel repo) si disabilitano **solo** le accensioni/modulazioni automatiche; il controllo manuale e Google Home restano sempre disponibili (§4.2). Tutto il resto del documento (firmware, endpoint, Google Home) resta valido.

---

## 0. Stato attuale del progetto (letture obbligatorie prima di scrivere codice)

### 0.1 Mappa del repo
```
SmartSprinkler/
├── firmware/                  # PlatformIO — ESP32-CAM (Arduino framework), NON dentro BayesianSprinkler
│   ├── platformio.ini         # env: esp32 (breadboard, relè active-HIGH) · esp32_pcb (active-LOW, -DWITH_PCB) · nano
│   ├── src/esp32/             # main.cpp (loop, pin, routes), camera, event_log, event_publisher
│   ├── src/model/             # command.h · status.h · route.h (pattern ICanBeDeserialized)
│   ├── src/services/          # CommandManager (route Mongoose, OTA /update), …
│   ├── src/sensors/           # actuator.h/cpp (già gestisce polarità relè con flag WITH_PCB), DHT, float sensor
│   ├── src/utils/             # time.h (timeStatus_t: timeNotSet/timeNeedsSync/timeSet)
│   ├── test/                  # test nativi PlatformIO (test_command_model.cpp, arduino_mock.h)
│   └── version.txt + extra_script.py   # marker versione FW generato in fw_version.h (OTA)
├── BayesianSprinkler/
│   ├── config.yaml            # host/port, timezone Europe/Rome, esp.base_url, esp.poll_interval (1800 s), thresholds, plants
│   ├── src/bayesian_sprinkler/
│   │   ├── api.py             # FastAPI: endpoint, ciclo inferenza in background, audit log
│   │   ├── bayesian_network.py # SmartSprinklerBN (pgmpy: TabularCPD + VariableElimination)
│   │   ├── database.py        # SQLite: sensor_history · service_config (key/value) · plant_telemetry · notifications
│   │   ├── sensor_client.py   # ESP32Client: GET {esp}/status (poll), …
│   │   ├── notifier.py · audit_log.py · local_time.py
│   │   └── simulation_router.py · refine_weights.py
│   ├── tests/                 # pytest (baseline 168; tests/test_email.py escluso — richiede credenziali SMTP)
│   ├── API.md · README.md
│   └── web_frontend/          # React 18 + Vite + Tailwind + recharts; test vitest (baseline 6)
├── smartsprinkler_app/        # Flutter — FUORI SCOPE per questa feature
├── hardware/                  # KiCad — escluso da commit (sempre untracked)
└── mega_full-erc.rpt          # escluso da commit (sempre untracked)
```

### 0.2 Stack reali (corregge i falsi presupposti dell'originale)
| Layer | Originale (sbagliato) | Reale |
|---|---|---|
| Firmware | "`.ino` / Arduino" | PlatformIO, `framework = arduino`, board `esp32cam`, HTTP Mongoose (ArduinoMongoose), JSON ArduinoJson, test nativi in `firmware/test/` |
| Backend | "FastAPI/Flask/Node a scelta" | FastAPI + **pgmpy** (solo la BN **irrigazione**; la luce **non** usa una BN ma profili deterministici), SQLite, `config.yaml` |
| Frontend | "React/Vue/vanilla a scelta" | React 18 + Vite + **Tailwind** + **recharts**, test **vitest** |
| Config | "storage/DB a scelta" | `service_config` (tabella key/value) per override persistiti + `config.yaml` per i default |
| Notifiche | non menzionate | tabella `notifications` + `notifier.py` + dedup day-scoped (`notification_exists_with`) + bell del portale |

### 0.3 Protocollo MCU ↔ Backend (da rispettare)
- **Backend → ESP:** `GET {esp}/status` ogni `esp.poll_interval` (1800 s) via `ESP32Client`; comandi irrigazione via `POST {esp}/command` (`Action`: START/STOP/DISPENSE_SPECIFIC_AMOUNT + `Target` pianta).
- **ESP → backend:** batch di eventi via `POST /api/esp/events` (`EventPublisher`, backoff 5→60 s, servito da `CommandManager::poll()`); OTA via `POST /api/esp/ota` (relè) + `GET /api/esp/version`.
- **Route firmware:** registro in `Hashtable<String, Route>` con handler + payload `ICanBeDeserialized` (vedi `CommandManager::setup_routes`).

### 0.4 Pattern da riusare (non reinventare)
- **Endpoint/estado luce** → stesso shape di `POST /api/service/watering-mode` (validazione 422, persistenza in `service_config`, risposta `{status, ...}`).
- **Persistenza config** → default in `config.yaml`, override in `service_config` (come `watering_plan`, caricato all'avvio).
- **Audit** → `audit_log.py` con forma dei messaggi invariata per i log esistenti; nuovi eventi luce aggiunti come nuove voci, mai modificando le vecchie (i test leggono le stringhe).
- **Notifiche** → `notifier.py` + dedup giorno (`substr(created_at,1,10)` con `local_time.now_local()`), badge "non aperta E non letta".
- **Test** → pytest backend, vitest web, test nativi PlatformIO con `arduino_mock.h` (vedi `test/test_command_model.cpp`).

### 0.5 Vincoli di repo (obbligatori)
- **Nessun commit/push/PR senza ordine esplicito**; prima del commit: lista file + messaggio, attesa OK. `hardware/` e `mega_full-erc.rpt` **sempre esclusi**.
- Vietati: `as any`, `@ts-ignore`, `@ts-expect-error`, `catch` vuoti, cancellare/neutralizzare test per far passare i check.
- Regressione vietata sulle baseline: `pytest --ignore=tests/test_email.py` (168+), `npm test` + `npm run build`, `flutter analyze` (14 preesistenti) + `flutter test` (62), `pio run` + `pio test`.
- `tests/test_email.py` resta rosso per credenziali SMTP (noto, non toccare).

---

## 1. Contesto hardware e vincoli di sicurezza (prototipo → PCB)

- **Relè luce:** modulo relè esterno compatibile con ESP32/Arduino, pilotato da MCU. Polarità **configurabile** (`RELAY_ACTIVE_LOW`): il repo già lo fa per la pompa con `WITH_PCB` (env `esp32_pcb` = active-LOW, `esp32` = active-HIGH) — allinearsi allo stesso meccanismo (build flag o campo di config).
- **Driver LED:** `QB-65W` (68–82 V DC a corrente costante), ingresso potenziometro 2 fili (0–1 MΩ, 2,85 V DC a vuoto).
- **Vactrol (logica invertita):**
  - MCU: pin PWM → resistenza 220–330 Ω → anodo LED Vactrol; catodo a GND.
  - Driver: LDR saldata al posto dei due fili del potenziometro.
  - `PWM = 0` (duty 0) → LED spento, LDR al buio (~4 MΩ, fuori finestra) → **lampada 100 %**; `PWM = VACTROL_MAX_PWM` (duty pieno) → LDR illuminata → **lampada 0 %**. Attenzione: la pianta risponde solo nella banda alta del drive — vedere §3.2.
- **Pin ESP32-CAM (verificati in Fase 1, fonte: `firmware/README.md`):** occupati — camera (0, 5, 18, 19, 21, 22, 23, 25, 26, 27, 32, 34, 35, 36, 39), **GPIO 12** relè pompa, **GPIO 13** servo, **GPIO 14/15** UART Nano, **GPIO 16** PSRAM (evitare). **Assegnati alla luce: `PIN_LIGHT_RELAY = GPIO 2` e `PIN_LIGHT_VACTROL_PWM = GPIO 3`** (PWM via LEDC; GPIO 3 = UART0 RX → l'adattatore USB-TTL va scollegato mentre il dimmer gira; i log seriali su TX0/GPIO 1 restano attivi). **GPIO 4 = flash LED della camera**: hard-wired, forzato `OUTPUT`/`LOW` in `setup()` per tenerlo spento senza saldare. Fallback, se servissero SD card o flash: GPIO 1/3 (serial, sacrificando il debug seriale) — con il Vactrol già su 3, il fallback residuo è GPIO 1.
- **Fail-safe:**
  - Al boot/reset: relè **OFF**, PWM a valore sicuro, finché rete e comandi non sono inizializzati — vale anche per il flag `autoEnabled` della luce (§4.2): **finché il backend non ha inviato `POST /light` con `autoEnabled: true`, nessuna accensione programmata** (default di sicurezza = automatica disattivata; i comandi manuali restano accettabili).
  - **Anti-chattering** relè: cooldown ≥ `RELAY_MIN_SWITCH_INTERVAL_MS` (default **1000 ms**, ribassato da 120 s) tra commutazioni — il comando non viene mai scartato, solo rimandato al tick successivo.
  - Orario non sincronizzato (`timeStatus_t != timeSet`): **nessuna accensione programmata** finché NTP non ha agganciato (stato `LIGHT_OFF` + evento di log), salvo override manuale esplicito.
  - Posizione **outdoor** (`useLocation: 'outdoor'`, §4.2): **nessuna accensione o modulazione automatica**; comandi manuali (pannello) e Google Home restano sempre accettabili. Le protezioni termiche (`THERMAL_THROTTLE`/`EMERGENCY_OFF`) restano attive in ogni caso.

---

## 2. Fase 1 — Analisi del repository (concreta)

Prima di scrivere codice, leggere:
1. **Firmware:** `firmware/src/esp32/main.cpp` (pin, loop, registrazione route), `firmware/src/services/CommandManager.*` (dispatch route, OTA), `firmware/src/model/{command,status,route}.h` (pattern di serializzazione), `firmware/src/sensors/actuator.*` (polarità relè), `firmware/src/esp32/event_log.*` + `event_publisher.*` (telemetria), `firmware/test/*` (mock e stile dei test), `firmware/platformio.ini`.
2. **Backend:** `bayesian_sprinkler/api.py` (endpoint esistenti, `_inference_cycle`, ciclo background), `bayesian_network.py` (costruzione CPD — **solo irrigazione**, non riusata per la luce), `database.py` (schema), `sensor_client.py` (polling ESP), `notifier.py`, `audit_log.py`, `local_time.py` (fuso `Europe/Rome`, usato dalla rotazione stagionale), `config.yaml`, `tests/test_notifications.py` (stile dei test).
3. **Web:** `web_frontend/src/services/api.js` (client centralizzato con `bayesianUrl`), `components/ControlPanel.jsx`, `TelemetryPanel.jsx`, `SettingsPanel.jsx`, `ChartsView.jsx`, `App.jsx` (layout), `services/*.test.js` (stile vitest).
4. **Punti aperti da risolvere in questa fase:**
   - **NTP: RISOLTO** — `configTzTime(...)` già presente in `firmware/src/esp32/main.cpp` (Europe/Rome con DST) con fallback orologio server in `EventLog` (`timeSynced()`, `epochSec()`). Il `LightController` usa questo orologio: **nessun secondo NTP**.
   - **Pin luce: ASSEGNATI** — `PIN_LIGHT_RELAY = 2`, `PIN_LIGHT_VACTROL_PWM = 3` (GPIO 3 = UART0 RX, USB scollegato in uso; GPIO 4 = flash LED forzato LOW, dettagli in §1).
   - **Profilo di crescita:** non esiste rilevamento CV; si sceglie **manualmente** da config/frontend (o in `auto` dalla rotazione stagionale), default `ADULT_VEGETATIVE`. L'estensione con rilevamento via ESP32-CAM è futuro (§8).

---

## 3. Fase 2 — Firmware: modulo `LightController`

Modulo disaccoppiato `firmware/src/services/LightController.h` / `.cpp` (sede già inclusa da `build_src_filter`).

### 3.1 Config
- `PIN_LIGHT_RELAY`, `PIN_LIGHT_VACTROL_PWM` (LEDC channel 2, 5 kHz, **12 bit**), `RELAY_ACTIVE_LOW`, `VACTROL_MIN_PWM`/`VACTROL_MAX_PWM` (default 0/4095), `VACTROL_DIM_MIN` (default 0.90) / `VACTROL_DIM_RATIO` (default 8.433) — curva di calibrazione §3.2 —, `RELAY_MIN_SWITCH_INTERVAL_MS` (default 1000), `RAMP_STEP_MS`/durata rampa.

### 3.2 Percentuale → PWM invertito
- API ad alto livello `setTargetPercent(float [0,100])`.
- **Drive invertito a 12 bit:** `duty ∈ [0, 4095]`, `duty 0` → lampada spenta, `duty 4095` → lampada al massimo; il PWM riportato è `pwm = 4095 - duty` (0 = massima luce). `percent == 0` è un caso speciale: ritorna sempre `VACTROL_MAX_PWM` (duty 0), così notte/off resta buio anche con la calibrazione tarata male.
- **Pianta misurata (dato reale, non modello):** con la build lineare (`duty = percentuale`), l'app di misura dà

  | duty | 0 % | 10 % | 25 % | 50 % | 75 % | 90 % | 95 % | 100 % |
  |---|---|---|---|---|---|---|---|---|
  | lux | 63 (ambiente) | 2290 | 2290 | 2290 | 2290 | 2543 | 2844 | 21449 |

  La lampada resta **al minimo per tutto il duty ≤ 90 %** e poi cresce **esponenzialmente** nell'ultimo 10 % di duty: `L(d) = 2543 · e^(K·(d − 0.90))` con `K = ln(21449/2543)/0.10 = 21.32` (per unit duty), rapporto `L(100 %)/L(90 %) = 8.433`.
- **Curva di calibrazione (inversa dell'esponenziale — la luce diventa proporzionale allo slider):**
  ```
  P0   = 100 / VACTROL_DIM_RATIO                       // 11.86 % dello slider
  K    = log(VACTROL_DIM_RATIO) / (1 - VACTROL_DIM_MIN) // 21.32
  duty = 0                                        se percent == 0
       = VACTROL_DIM_MIN * percent / P0            se 0 < percent < P0   (rampa nella banda)
       = VACTROL_DIM_MIN + log(VACTROL_DIM_RATIO * percent/100) / K   se percent >= P0
  pwm  = VACTROL_MAX_PWM - duty * (VACTROL_MAX_PWM - VACTROL_MIN_PWM)
  ```
  con `VACTROL_DIM_MIN` (default 0.90, fondo della banda utile) e `VACTROL_DIM_RATIO` (default 8.433, `L(100 %)/L(90 %)` misurata). I due rami valgono esattamente `VACTROL_DIM_MIN` in `P0` (funzione continua) e `percent = 100` dà `duty = 1`. Poiché la pianta è esponenziale, la mappa logaritmica rende `lux ∝ percent` invece di far esplodere tutto negli ultimi punti dello slider. I due rami sotto `P0` cadono comunque nel minimo della lampada: non si può ottenere luce sotto ~12 % con questo hardware.
- **Protocollo di calibrazione (rifare dopo ogni cambio della rete di pilotaggio):**
  1. build con la curva attuale, slider a passi dell'1 % su 88 → 100 %, **5 s di attesa a ogni punto** (LDR del dimmer lenta) e telefono sempre nella stessa posizione;
  2. annota `lux(90 %)` e `lux(100 %)` → `VACTROL_DIM_RATIO = lux(100)/lux(90)`;
  3. verifica che sotto il 90 % di duty la luce resti al minimo: se la salita comincia prima (es. 85 %), abbassa `VACTROL_DIM_MIN` di conseguenza;
  4. ricontrolla 0 % = buio e 100 % = massimo, e che 50 % ≈ metà luce (il test `light_is_proportional_to_slider` copre la formula, l'occhio copre la pianta).

### 3.3 Macchina a stati non bloccante (`update()` nel `loop()`, mai `delay()`)
- `LIGHT_OFF` (relè aperto, PWM = minimo luminoso), `RAMP_UP` (chiusura relè → settle ~500 ms → rampa verso target), `ACTIVE` (segue target con transizione dolce), `RAMP_DOWN` (rampa a 0 % → apertura relè), `THERMAL_THROTTLE` / `EMERGENCY_OFF`.
- Cooldown anti-chattering su ogni commutazione relè.

### 3.4 Comandi e telemetria
- **Nuova route firmware `POST /light`** (pattern `Route` + payload `LightCommand` in `src/model/`, stesso stile di `command.h`): `{mode: auto|manual|off, autoEnabled, targetPercent, photoperiodStart, photoperiodEnd, rampMinutes, overrideExpiresAt?}`.
  **Non** estendere `POST /command` (è il dominio irrigazione con `Target` pianta).
  Il **profilo di crescita vive solo nel backend** (§4): l'ESP riceve finestra fotoperiodica, percentuale target e flag `autoEnabled` già risolti (rotazione o manuale) — nessuna logica di stagione né di posizione nel firmware.
  Con `autoEnabled: false` (posizione outdoor, §4.2) il firmware **non esegue alcuna accensione o modulazione programmata**, indipendentemente da fotoperiodo e orologio; i comandi **manuali** (`mode: manual` + `targetPercent`, da pannello o Google) restano sempre eseguiti.
- **`GET /status`** (già pollato dal backend): aggiungere oggetto `light`: `{relay, currentPercent, targetPercent, appliedPwm, state, mode, autoEnabled, timeSynced}`.
- **Eventi** via `EventLog`/`EventPublisher` su transizioni di stato e condizioni di sicurezza (es. `light_thermal_throttle`, `light_emergency_off`) → arrivano in `/api/esp/events`.
- Orario locale dall'orologio **già presente** (`configTzTime` in `main.cpp` + `EventLog::timeSynced()`): fotoperiodo eseguito nel firmware; se l'orologio non è sincronizzato → nessuna accensione programmata.

### 3.5 Test firmware (obbligatori)
Nuovo `firmware/test/test_light_controller.cpp` su `arduino_mock.h` (stile `test_command_model.cpp`):
- conversione `0 % → MAX_PWM`, `100 % → MIN_PWM`, clamping fuori range;
- proporzionalità della curva: per `percent ≥ P0` la luce attesa `e^(K·(duty − MIN))/RATIO` insegue `percent/100` entro 2 %, continuità dei due rami in `P0`, monotonia su tutto lo slider;
- sequenza `LIGHT_OFF → RAMP_UP → ACTIVE → RAMP_DOWN → LIGHT_OFF` (mock di `millis()`);
- **`autoEnabled: false` (outdoor) → nessuna accensione/modulazione programmata**: fotoperiodo attivo + orologio sync → relè resta OFF; comando **manuale** con `targetPercent` → eseguito normalmente;
- cooldown relè rispettato (nessuna commutazione più ravvicinata di `RELAY_MIN_SWITCH_INTERVAL_MS`);
- boot fail-safe (relè OFF).

---

## 4. Fase 3 — Backend: profili di crescita e rotazione stagionale

### 4.1 Motore decisionale (nessuna rete Bayesiana dedicata alla luce)
Nuovo modulo `bayesian_sprinkler/lighting_profiles.py`: **nessuna BN per lo sviluppo della pianta** — il target è deterministico, derivato da un **profilo di crescita** a stati chiari, con derating termico applicato sopra. La BN irrigazione (`SmartSprinklerBN`) non viene toccata: i 168 test esistenti restano verdi.

**Profili (3 stati, valori di partenza scalabili da config):**

| Stato | Fotoperiodo | Intensità | Scopo |
|---|---|---|---|
| `ADULT_VEGETATIVE` (Crescita / Mantenimento) | 14–16 h (default 15 h) | 75–85 % (default 80 %) | standard di crescita e mantenimento |
| `FLOWERING_FRUITING` (Fioritura e maturazione frutti) | 14–16 h (default 15 h) | 85–100 % (default 95 %), **massima consentita dal driver e dalla temperatura** | spingere capsaicina e allegagione |
| `OVERWINTERING` (Svernamento / mantenimento invernale indoor) | 10–12 h (default 11 h) | 40–60 % (default 50 %) | far superare l'inverno alle piante adulte senza stress né spreco di corrente |

- **Fuori fotoperiodo → `off`** (riposo notturno obbligato per i Capsicum): la finestra è `photoperiod_start` + `photoperiod_hours` **del profilo effettivo**.
- **Derating termico con isteresi (continuo, sopra il target del profilo):** `T > 30 °C` → riduzione proporzionale; `T > 34 °C` → off; ripresa solo quando `T < 29 °C`. L'intensità effettiva è sempre `min(intensità profilo, cap driver, cap derating)` — per `FLOWERING_FRUITING` tocca il 100 % solo se driver e temperatura lo consentono.
- `discretize_time_of_day()` di `bayesian_network.py` è **dell'irrigazione** (bucket night/morning/midday/evening): non riusarlo per il fotoperiodo, che ha finestra propria (inizio + durata).
- La finestra diurna del profilo è **centrata sul mezzogiorno solare** (finestra simmetrica intorno a mezzogiorno, calcolata da latitudine + data) per non allungare artificialmente la notte ai bordi.

### 4.2 Vincolo indoor/outdoor (riuso dell'impostazione esistente `useLocation`)
All'aperto c'è già la luce del sole: la gestione automatica della luce va **disabilitata**. Il repo **ha già** l'impostazione di posizione — **riusarla, non introdurne una nuova**:

- **Esistente:** `useLocation: 'indoor' | 'outdoor'` (default `indoor`) in `web_frontend/src/services/settings.js`, opzioni in `components/setupOptions.js` (*"In casa" / "All'aperto"*), selezionabile in `SetupModal` e in `SettingsPanel` → sezione **"Ambiente"**.
- **Propagazione al backend (necessaria):** oggi vive solo in `localStorage` del browser; va **inviata con `POST /api/lighting/config`** e persistita in `service_config` (dentro `lighting_config.useLocation`, pattern `watering_plan`), default `indoor`. Così la soppressione resta attiva anche con il browser chiuso.

**Il vincolo riguarda SOLO le accensioni e le modulazioni automatiche.** Con `useLocation: 'outdoor'`:

- il ciclo automatico **non comanda il relè**: nessuna accensione programmata (finestra fotoperiodica), **nessuna rotazione di profilo** e nessuna modulazione automatica di intensità; se al passaggio in outdoor la luce era accesa *in automatico* viene spenta una volta (transizione singola, cooldown anti-chattering rispettato), poi resta ferma;
- `GET /api/lighting/status` → `autoSuppressed: true`, `reason: "useLocation: outdoor"`, `mode` invariato; nessuna riga di rotazione scritta in `light_history`;
- **override dal pannello: consentiti** (toggle ON/OFF + slider) — non sono accensioni automatiche; alla scadenza dell'override si rientra in *automatica sospesa* (luce spenta), **non** in accensione programmata;
- **Google Home: sempre disponibile** (§6.4) — nessun rifiuto in base alla posizione;
- **protezioni termiche attive sempre** (derating/emergency off, anche su comandi manuali): sono sicurezza, non "gestione automatica".

Con `useLocation: 'indoor'` → flusso completo di §4.3+ (rotazione, profili, override, Google Home).

- Il cambio di posizione segue la stessa sincronizzazione del cambio profilo (§4.6): l'ESP riceve `autoEnabled: false/true`. È una voce **nuova** in `audit_log` (le stringhe esistenti non cambiano).
- **Auto-detection della posizione** (sensore di luce): non previsto, futura estensione (§8).

### 4.3 Rotazione stagionale automatica (piante di peperoncino a Montecchio Emilia, RE)
Habanero, Naga Morich e Carolina Reaper sono *Capsicum chinense*: in clima emiliano (44,65° N, fuso `Europe/Rome`) il ciclo è annuale — trapianto outdoor a metà maggio (ultime gelate ~metà aprile), allegagione e raccolta da giugno a fine ottobre, svernamento da novembre.

Con `profile_mode: auto` il profilo effettivo è funzione della **data locale**:

| Finestra (`MM-DD`) | Profilo | Motivo |
|---|---|---|
| **1 nov – fine febbraio (28/29)** | `OVERWINTERING` | notti lunghe: pianta in svernamento indoor / post-raccolta |
| **1 mar – 31 mag** | `ADULT_VEGETATIVE` | acclimatamento, trapianto a metà maggio, crescita vegetativa |
| **1 giu – 31 ott** | `FLOWERING_FRUITING` | allegagione e maturazione dei frutti, fino a raccolta |

- Le finestre sono dichiarate in config come **date di inizio** `MM-DD` (l'intervallo termina il giorno prima dell'inizio della finestra successiva): il caso `OVERWINTERING` **avvolge l'anno** (nov → dic → gen → feb), quindi la comparazione usa una data riferita a un anno fittizio — gestione esplicita e testata sui bordi 28/29 feb → 1 mar, 31 mag → 1 giu, 31 ott → 1 nov (§4.8).
- `profile_mode: manual` → il profilo scelto da frontend/config resta fisso e la rotazione si sospende (`profile_source: manual`).
- Ogni cambio di profilo ricalcola fotoperiodo e target intensità, risincronizza l'ESP (§4.6) e scrive una riga in `light_history` con `reason = "rotazione: <profilo>"`.
- `GET /api/lighting/status` espone `profile`, `profile_mode`, `profile_source` (`seasonal_rotation` | `manual`) e `next_switch_at` (prossima rotazione attesa).
- Correzione stagionale manuale (es. inverno mite o trapianto anticipato): si passa a `profile_mode: manual` con lo stato desiderato, senza toccare il codice.

### 4.4 Configurazione e persistenza
- Default in `config.yaml` (nuova sezione `lighting:`):
  - **`useLocation` (`indoor` | `outdoor`, default `indoor` — impostazione esistente, vedi §4.2)**, `profile_mode` (`auto` | `manual`), `profile` (usato solo se `manual`, default `ADULT_VEGETATIVE`), `timezone: Europe/Rome`, `latitude: 44.65` (Montecchio Emilia, RE);
  - tabella `profiles` con i 3 stati (`photoperiod_hours`, `intensity_percent`, `intensity_range`);
  - `seasonal_windows` (date di inizio `MM-DD` per profilo, vedi §4.3);
  - `photoperiod_start` (opzionale, default: centrato sul mezzogiorno solare), `ramp_minutes`, `temp_derating_*`, `temp_emergency_*`, limiti calibrazione Vactrol.
- Override in `service_config` (key `lighting_config`), caricato all'avvio (pattern `_load_watering_plan`): qui vive il **profilo scelto dal frontend** (come `profile_mode: manual` + `profile`) e vince sui default di `config.yaml`.
- Fotoperiodo e intensità per profilo sono **sovrascrivibili per intero** (stato, non valori sparsi): cambiare `FLOWERING_FRUITING.intensity_percent` da config non richiede commit.

### 4.5 Endpoint REST (shape coerente con `API.md`)
- `GET /api/lighting/status` → **`autoSuppressed` + `reason` (posizione outdoor)**, relè, % attuale, % target, PWM, modalità, stato, **profilo effettivo + `profile_source` + `next_switch_at`** (motivo della decisione), `timeSynced`.
- `POST /api/lighting/config` → `useLocation` (posizione, già esistente nel frontend), `profile_mode`, `profile` (se manuale), fotoperiodo, rampe, soglie (validazione 422 sui payload, come `watering-mode`).
- `POST /api/lighting/override` → ON/OFF + slider 0–100 % con `expiresAt` opzionale (scadenza → ritorno alla modalità precedente; l'override **non** cambia il profilo, solo la percentuale comandata). **Funziona sempre**, anche con `useLocation: outdoor` (§4.2).
- `GET /api/lighting/history` → serie storica per i grafici.

### 4.6 Sincronizzazione backend → firmware
- Dopo ogni config/mode/override accettata **e a ogni cambio di profilo o di posizione (`useLocation`)**, il backend invia `POST {esp}/light` con la config effettiva (stesso modo in cui chiama `POST {esp}/command`).
- Se l'ESP non risponde: salvare comunque (lo stato è sul server) e **rinviare al prossimo poll** (`esp.poll_interval`) — non perdere lo stato.
- Il ciclo luce del backend ricalcola profilo effettivo (rotazione), fotoperiodo e target intensità e li applica; **non** modificare la forma dei log di audit esistenti (i test leggono le stringhe).

### 4.7 Storico e notifiche
- Nuova tabella `light_history` (`timestamp, mode, profile, current_percent, target_percent, relay, state, temperature_c, reason` + indice su `timestamp`): **non** aggiungere colonne NOT NULL a `sensor_history` (romperebbe le righe esistenti).
- Su `EMERGENCY_OFF`/derating critico → notifica via `notifier.py` con **dedup day-scoped** (`notification_exists_with`) e badge "non aperta E non letta".

### 4.8 Test backend (obbligatori)
Nuovo `tests/test_lighting.py`:
- **posizione outdoor (`useLocation: 'outdoor'`):** `autoSuppressed: true`, nessuna accensione/modulazione automatica, nessuna riga di rotazione in `light_history`; override pannello **accettati** (anche in scadenza → rientro in automatica sospesa); rotazione/profilo riprendono tornando a `indoor` con risincronizzazione ESP;
- **rotazione stagionale:** data locale → profilo, con casi di bordo 28/29 feb → 1 mar, 31 mag → 1 giu, 31 ott → 1 nov e wrap di anno per `OVERWINTERING`; `profile_mode: manual` disattiva la rotazione;
- **profili:** fotoperiodo e intensità dei 3 stati; fuori fotoperiodo → off; `min(profilo, cap derating)` con casi di bordo;
- **derating** isteresi (30/34/29 °C) con casi di bordo;
- API: 422 su payload invalidi, persistenza in `service_config`, risposta strutturata (`profile`, `profile_source`, `next_switch_at`);
- sync firmware con `ESP32Client` mockkato (invio `POST /light` anche al cambio di profilo, retry a poll successivo);
- storico: scrittura/lettura `light_history`; notifiche: dedup giorno.

---

## 5. Fase 4 — Frontend web

1. **`components/LightingPanel.jsx`** (nuova card, stile Tailwind di `ControlPanel.jsx`: bianca, `rounded-xl`, bordi `border-gray-200`):
   - **posizione outdoor** (`useLocation === 'outdoor'`, da `loadSettings()`): banner *"Automatica sospesa — all'aperto c'è già la luce del sole"*, badge `autoSuppressed`; **controlli manuali attivi** (modalità, toggle, slider, override scaduto → spento);
   - indicatore relè ON/OFF + stato ciclo (Alba / Attiva / Tramonto / Notte / Protezione termica / Automatica sospesa);
   - gauge/barra intensità attuale e target (`recharts` o barra semplice);
   - badge motivo decisionale (es. *"Profilo Fioritura – 92 %"*, *"Profilo Svernamento (auto) – 50 %"*, *"Prossima rotazione: 1 nov"* o *"Derating termico: 31,5 °C"*);
   - selettore modalità **Automatica / Manuale / Off**; in manuale: toggle ON/OOFF + slider `0–100 %` **debounced** verso `POST /api/lighting/override`.
2. **`SettingsPanel.jsx`** — sezione **Illuminazione**: **riusare il selettore "Ambiente" già presente** (`useLocation` Indoor/Outdoor, `LOCATION_OPTIONS` da `setupOptions.js` — Outdoor = automatica sospesa, §4.2, salvato nel payload di `POST /api/lighting/config`), poi **profilo di crescita** con selettore **Auto (rotazione stagionale) / manuale** e i 3 stati (`ADULT_VEGETATIVE`, `FLOWERING_FRUITING`, `OVERWINTERING`) con i loro range in evidenza, ora di inizio fotoperiodo (default: mezzogiorno solare), durata (default 15 h), rampe alba/tramonto (min), soglie temperatura, limiti calibrazione Vactrol. Salvataggio nel pattern esistente (persistenza lato server + toast).
3. **`services/api.js`** — `fetchLightingStatus`, `setLightingConfig`, `lightingOverride` con il **client centralizzato** (base `bayesianUrl` da settings — usare sempre il client esistente, non fetch raw, per non riprodurre il bug URL già risolto).
4. **`ChartsView.jsx`** — serie `intensità %` (recharts) con toggle, accanto alle serie esistenti (stesso x-axis condiviso, gap dove manca il dato).
5. **Test vitest** (stile `services/health.test.js`): logica pura — mapping stato→percentuale, validazione form, scadenza override, etichette dei 3 profili, banner "automatica sospesa" con `useLocation: 'outdoor'`. Baseline 6/6 + `npm run build` devono restare verdi.

---

## 6. Fase 5 — Google Home: luce dimmerabile "Sole"

Integrazione come **Google Smart Home Action** con fulfillment nel backend FastAPI: Google invoca il pubblico endpoint, il backend traduce nei comandi luce già esistenti. **Nessuna modifica firmware né app.**

### 6.1 Requisiti esterni (setup a carico dell'utente — accounts, non codice)
- Progetto **Google Cloud** + **Actions Console** con action *Smart Home*; utente aggiunto nei **test users**.
- **URL pubblico HTTPS** verso il fulfillment: il server gira in LAN → tunnel (consigliato `cloudflared`, gratuito, senza port forwarding), oppure `ngrok`, oppure port forwarding + dominio/certificato. Scelta e istruzioni documentate in `README.md`, il codice resta indipendente dal tunnel scelto.
- **Client OAuth2** generato in Actions Console (client_id/client_secret) per l'account linking.

### 6.2 Dispositivo Google
- `id: "sole"`, `type: action.devices.types.LIGHT`, `name: "Sole"`, `willReportState: false` (prototipo).
- **Traits:** `action.devices.traits.OnOff` + `action.devices.traits.Brightness` → si presenta come luce dimmerabile.
- **Stato lato server:** cache in `service_config` (key `light_state_cache`, aggiornata dal ciclo luce e dai comandi Google): `on` (relè/target > 0) e `brightness` (percentuale target 0–100), più l'esito dell'ultimo poll ESP per `online`.

### 6.3 Endpoint fulfillment (FastAPI, prefisso `/api/google-home/`)
- **`POST /api/google-home` → dispatcher**: Google manda SYNC, QUERY ed EXECUTE a un **unico Cloud fulfillment URL**; questo route legge `intent` e smista al handler dedicato sotto. Il fulfillment URL configurato nel console deve puntare qui (non a `/execute`, che accetta solo EXECUTE e risponderebbe 400 su SYNC/QUERY).
- `POST /api/google-home/sync` → SYNC: elenco dispositivi con `agentUserId` fisso (utente singolo) e il device "Sole" con i due trait.
- `POST /api/google-home/query` → QUERY: `{ "sole": { online, on, brightness } }` dallo stato server (ultimo noto); ESP oltre soglia di poll → `online: false`.
- `POST /api/google-home/execute` → comandi:
  - `action.devices.commands.OnOff` (param `on`) → accendi/spegni;
  - `action.devices.commands.BrightnessAbsolute` (param `brightness` 0–100) → imposta percentuale.
  - Applicati **attraverso lo stesso percorso dell'override luce** (sorgente `google`), poi `POST {esp}/light`; risposta con stati aggiornati e codici errore Google mappati (`deviceOffline`, `protocolError`, `commandFailed`) se l'ESP non risponde.
- **Account linking OAuth2 (minimo, utente singolo):** `GET /api/google-home/authorize` + `POST /api/google-home/token` (authorization code + refresh token), client_id/secret da env/config, nessun DB utenti. Flusso documentato in `API.md`.

### 6.4 Interazione con le modalità luce
- Un comando Google agisce come **override manuale con sorgente `google`** (senza scadenza): la modalità automatica resta sospesa finché non viene ripristinata dal portale — stesso comportamento dell'override dal pannello.
- **Posizione outdoor (`useLocation: 'outdoor'`):** Google Home **funziona sempre** — QUERY e EXECUTE si comportano come in indoor: OnOff e BrightnessAbsolute vengono accettati e applicati come override sorgente `google`, nessun rifiuto in base alla posizione. L'unica differenza è che, in modalità Automatica, rotazione e fotoperiodo restano sospesi finché la posizione è `outdoor` (§4.2).
- QUERY/EXECUTE **non** toccano il ciclo luce (profilo/rotazione) né i log di audit esistenti (forma dei messaggi invariata).

### 6.5 Sicurezza e vincoli
- Solo route `/api/google-home/*`, senza cookie/sessioni; validazione payload (400/422), nessuna porta extra esposta sul LAN oltre al tunnel scelto.
- **Report State (HomeGraph)** → futuro (richiede service account Google); con `willReportState: false` lo stato si aggiorna al prossimo QUERY, accettabile per prototipo.
- La response di EXECUTE deve essere inviata **dopo** l'invio a `POST {esp}/light` (Google ha timeout ~10 s): l'invio firmware usa il client già esistente con timeout breve; in caso di timeout rispondere con `deviceOffline` e lasciare lo stato server aggiornato (coerente con il retry al prossimo poll di §4.6).

### 6.6 Test (obbligatori)
Nuovo `tests/test_google_home.py`:
- payload SYNC/QUERY/EXECUTE con shape realistica di Google (requestId, intent, selector);
- SYNC restituisce "Sole" con `OnOff` + `Brightness`;
- QUERY dallo stato cache; `online: false` con ESP offline (mock `ESP32Client`);
- EXECUTE OnOff/BrightnessAbsolute → invio `POST /light` mockkato + stato cache aggiornato; mappatura errori (`deviceOffline`);
- OAuth: authorize → token → refresh grant (credenziali di test da env).
- Posizione outdoor (`useLocation: 'outdoor'`): EXECUTE OnOff/BrightnessAbsolute → **sempre** accettato, invio `POST /light` mockkato e cache aggiornata (nessun rifiuto per la posizione); QUERY coerente.
- Verifica manuale: Actions Console *"Test"* + app Google Home → "Ok Google, accendi Sole", "dimmera Sole al 50 %", "spegni Sole".

---

## 7. Fase 6 — Verifica, test e deliverables

### 7.1 Comandi di verifica (tutti obbligatori, con baseline)
```bash
# Firmware
cd firmware && pio run -e esp32 && pio run -e esp32_pcb && pio test -e esp32

# Backend (in BayesianSprinkler/, venv del repo)
.venv/bin/python -m pytest -q --ignore=tests/test_email.py    # baseline 168, atteso ≥168 + nuovi

# Frontend (in BayesianSprinkler/web_frontend/)
npm test && npm run build                                      # baseline 6/6 + build ✅

# Non-regressioni (app toccata solo se necessario)
cd ../../smartsprinkler_app && flutter analyze && flutter test # baseline 14 issue / 62 test
```

### 7.2 Verifica end-to-end
- Backend + web in locale: cambiare profilo/modalità → `POST /light` inviato a un ESP mock (o vero hardware), `GET /api/lighting/status` coerente (`profile`, `profile_source`, `next_switch_at`), serie in `light_history`, grafico aggiornato.
- **Rotazione stagionale:** con `profile_mode: auto` il profilo restituito è coerente con la data locale (test dei bordi in §4.8 + prova manuale spostando la data di sistema); passando a `manual` il profilo resta fisso e `profile_source` diventa `manual`.
- **Posizione:** con `useLocation: 'outdoor'` → `GET /api/lighting/status` restituisce `autoSuppressed: true`, nessuna accensione/modulazione automatica, override del pannello **funzionanti**, Google Home funzionante; tornando a `indoor` la rotazione/profilo riprendono e l'ESP viene risincronizzato.
- **Google Home:** payload `/api/google-home/*` verificati da `tests/test_google_home.py`; con Actions Console in *Test*: "Ok Google, accendi Sole" → override sorgente `google` → `POST /light`; "dimmera Sole al 50 %" → `brightness: 50`; "spegni Sole" → stato `off` in QUERY.
- Con hardware: boot con relè OFF, accensione a fotoperiodo con rampa, anti-chattering (nessun toggle più ravvicinato del cooldown `RELAY_MIN_SWITCH_INTERVAL_MS`), derating con fonte di calore, override manuale + scadenza, cambio di profilo a data di rotazione (finestra e intensità nuove).

### 7.3 Deliverables attesi
- Elenco file creati/modificati per layer (Firmware / Backend / Web / Google Home).
- Dove configurare i pin (`PIN_LIGHT_RELAY`, `PIN_LIGHT_VACTROL_PWM`) e `RELAY_ACTIVE_LOW`: in `firmware/src/esp32/main.cpp` accanto a `PIN_PUMP_RELAY`/`PIN_ROTARY_SERVO` (o build flag, come `WITH_PCB`), documentato in `firmware/README.md` (tabella pinout già presente).
- `API.md` aggiornato con gli endpoint `/api/lighting/*` e `/api/google-home/*` (incluse le istruzioni OAuth), README di repo aggiornati (compreso il tunnel HTTPS per Google) e la sezione `lighting:` di `config.yaml.example` con i 3 profili + `seasonal_windows` (finestre per Montecchio Emilia, RE).
- **Commit solo su ordine esplicito** (lista file + messaggio prima, OK dell'utente dopo); `hardware/` e `mega_full-erc.rpt` mai inclusi; PR aperta solo quando l'utente lo chiede.

---

## 8. Fuori scope (esplicito)
- **App Flutter:** nessuna modifica in questa feature (notifiche luce solo su richiesta esplicita futura).
- **PCB / `hardware/`:** nessuna modifica (sempre untracked).
- **Rilevamento della fase fenologica (CV) o automazione del profilo:** il profilo è manuale (frontend/config) o derivato dalla rotazione stagionale delle date; rilevare davvero lo stato della pianta via ESP32-CAM è una feature separata.
- **Auto-detection della posizione** (sensore di luce ambientale / lux): `useLocation` resta scelta esplicita dell'utente (Setup/Settings, §4.2); l'auto-detection è futura estensione.
- **Adattamento meteo del fotoperiodo** (copertura nuvolosa, radiazione effettiva): non previsto — la rotazione usa solo data/ora locale; si potrà aggiungere in futuro come correzione sopra il profilo.
- **Linearizzazione LDR (curva gamma/LUT):** solo punto di estensione documentato — oggi la linearizzazione è la curva logaritmica §3.2 (`VACTROL_DIM_MIN`/`VACTROL_DIM_RATIO`).
- **iOS background:** invariato (notifiche a app chiusa solo Android).
- **Setup esterno Google** (progetto Cloud/Actions, client OAuth, tunnel HTTPS): prerequisiti descritti in §6.1 ma **creati e gestiti dall'utente**; il codice del repo non li include.
- **Report State (HomeGraph)** e supporto a più utenti/dispositivi: futuro (§6.5).
