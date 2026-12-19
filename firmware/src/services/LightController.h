//
// Grow-light controller: relay ON/OFF + continuous intensity via the
// Vactrol (inverted PWM). Non-blocking state machine driven by update()
// from the main loop — never delay(), never busy-wait (spec §3.3 of
// docs/smart_lighting_implementation.md).
//
// Inputs are injected so the logic is fully unit-testable:
//   - configure():  resolved config from POST /light (backend owns the
//                   growth profile / seasonal rotation);
//   - set_clock():  local minutes-of-day + epoch + NTP flag, computed by
//                   the caller from the TZ configured via configTzTime;
//   - set_temperature(): ambient °C for the local thermal guard;
//   - update(now_ms): the state machine tick with an injected millis().
//
// Fail-safes (spec §1):
//   - boot => relay OFF, PWM at lamp-off, no scheduled ignition until the
//     backend sends autoEnabled=true;
//   - relay anti-chattering: >= RELAY_MIN_SWITCH_INTERVAL_MS between
//     switches (deferred, not dropped — retried on the next tick);
//   - clock not NTP-synced => no scheduled ignition (manual still runs);
//   - useLocation=outdoor (autoEnabled=false) => no scheduled ignition
//     and no automatic modulation, manual commands still executed;
//   - thermal protection applies to EVERY command, manual included.
//

#ifndef LIGHT_CONTROLLER_H
#define LIGHT_CONTROLLER_H

#include <stdint.h>

class LightController {
public:
    // Reported state. The ramp machine (LIGHT_OFF..RAMP_DOWN) is masked by
    // the thermal states while a protection is latched, because those are
    // safety conditions, not motion states.
    enum class State : uint8_t {
        LIGHT_OFF = 0,
        RAMP_UP,
        ACTIVE,
        RAMP_DOWN,
        THERMAL_THROTTLE,
        EMERGENCY_OFF,
    };

    enum class Mode : uint8_t {
        AUTO = 0,
        MANUAL,
        OFF,
    };

    // Resolved configuration pushed by the backend (POST /light).
    struct Config {
        Mode mode = Mode::OFF;
        bool auto_enabled = false;          // fail-safe default: no scheduled ignition
        float target_percent = 0.0f;        // 0..100, already profile+derating resolved
        uint16_t photoperiod_start_min = 0; // minutes since local midnight
        uint16_t photoperiod_end_min = 0;   // may wrap past midnight
        uint8_t ramp_minutes = 20;
        bool has_override_expiry = false;
        uint32_t override_expires_epoch = 0; // UTC seconds
    };

    // Wired to the firmware EventLog by main.cpp: category is always
    // "lighting" (the backend whitelist), (level, event, message) as-is.
    typedef void (*LogFn)(const char* level, const char* event, const char* message);

    // ── Constants (spec §1 / §3.1 / §4.1) ────────────────────────────
    // Inverted drive: duty 0 -> lamp 0 %, duty 1 -> lamp 100 %.
    // 12-bit (spec §3.2): the optocoupler only responds inside a narrow
    // duty band, so 8 bits would leave a handful of usable steps.
    static constexpr uint16_t VACTROL_MIN_PWM = 0;     // duty 0   -> lamp 0 %
    static constexpr uint16_t VACTROL_MAX_PWM = 4095;  // duty 100% -> lamp 100 %
    // Dimming calibration (spec §3.2), measured on the real rig: the lamp
    // sits at its minimum output for every duty up to 90 %, then rises
    // exponentially over the last 10 % of duty:
    //     duty  0 %      -> 63 lux (off)
    //     duty 10..75 %  -> 2290 lux (flat minimum)
    //     duty 90 %      -> 2543 lux
    //     duty 95 %      -> 2844 lux
    //     duty 100 %     -> 21449 lux   (ratio 8.433x over the band)
    // So the usable band is [VACTROL_DIM_MIN, 1.0] with an exponential
    // L(d) = L(90%) * e^(K*(d - MIN)), K = log(RATIO)/(1-MIN) = 21.32.
    // The slider is mapped onto that band with the *inverse* exponential
    // so perceived light stays proportional to the slider:
    //     p <= 0            -> duty 0 (dark guaranteed)
    //     0 < p < 100/RATIO -> duty = MIN * p / (100/RATIO)   (ramp to the band)
    //     p >= 100/RATIO    -> duty = MIN + log(RATIO * p/100) / K
    // Recalibrate MIN/RATIO with the 88..100 % sweep in the spec.
    static constexpr float VACTROL_DIM_MIN = 0.90f;     // bottom of the usable band
    static constexpr float VACTROL_DIM_RATIO = 8.433f;  // L(100%)/L(90%) measured
    static constexpr uint32_t RELAY_MIN_SWITCH_INTERVAL_MS = 1000UL;
    static constexpr uint32_t RELAY_SETTLE_MS = 500UL;
    static constexpr float THERMAL_DERATING_START_C = 30.0f;
    static constexpr float THERMAL_EMERGENCY_C = 34.0f;
    static constexpr float THERMAL_RESUME_C = 29.0f;
    static constexpr uint8_t PWM_CHANNEL = 2;        // LEDC channel (0/1 used elsewhere)
    static constexpr uint32_t PWM_FREQ_HZ = 5000;
    static constexpr uint8_t PWM_RESOLUTION_BITS = 12;

    // Lifecycle --------------------------------------------------------
    void begin(uint8_t relay_pin, uint8_t pwm_pin, bool relay_active_low,
               LogFn log_fn = nullptr);

    // Clock/inputs ----------------------------------------------------
    void set_clock(uint32_t epoch_sec, uint16_t local_minutes, bool time_synced);
    void set_temperature(float celsius);   // negative = unknown reading

    // Apply a backend config. Always accepted: validation happens in
    // LightCommand::from_json and server-side. Returns true when the
    // effective values changed (the caller may want to log it).
    bool configure(const Config& cfg);

    // State machine tick — call from loop() with the current millis().
    void update(uint32_t now_ms);

    // Introspection (GET /status, tests) ------------------------------
    State state() const { return _reported_state(); }
    Mode mode() const { return _cfg.mode; }
    bool auto_enabled() const { return _cfg.auto_enabled; }
    bool relay_on() const { return _relay_on; }
    float current_percent() const { return _current_percent; }
    float effective_target_percent() const { return _desired_target; }
    int applied_pwm() const { return _applied_pwm; }
    bool time_synced() const { return _time_synced; }
    bool thermal_emergency() const { return _thermal_emergency; }
    bool thermal_throttle() const { return _thermal_throttle; }
    const char* state_name() const;
    const char* mode_name() const;

    // Pure helpers (unit-tested) --------------------------------------
    // Inverted Vactrol mapping: 100 % -> MIN_PWM, 0 % -> MAX_PWM, clamped.
    static int percent_to_pwm(float percent);
    // "HH:MM" -> minutes since midnight; false when malformed.
    static bool parse_hh_mm(const char* text, uint16_t& minutes_out);
    // Window check with midnight wrap (end <= start means it wraps).
    static bool in_photoperiod(uint16_t now_min, uint16_t start_min, uint16_t end_min);

private:
    State _reported_state() const;
    void _log(const char* level, const char* event, const char* message);
    bool _set_relay(bool on, uint32_t now_ms);
    float _desired_percent() const;
    void _apply_thermal(float& target);
    void _write_pwm(int pwm);
    void _enter_state(State next, uint32_t now_ms);

    Config _cfg;
    LogFn _log_fn = nullptr;

    uint8_t _relay_pin = 0;
    uint8_t _pwm_pin = 0;
    bool _relay_active_low = false;
    bool _relay_on = false;
    bool _relay_switched_once = false;
    uint32_t _last_relay_switch_ms = 0;
    uint32_t _relay_closed_ms = 0;

    // Injected clock
    uint32_t _epoch_sec = 0;
    uint16_t _local_minutes = 0;
    bool _time_synced = false;
    float _temperature = -1.0f;

    // Ramp machine
    State _machine_state = State::LIGHT_OFF;
    float _current_percent = 0.0f;
    float _desired_target = 0.0f;
    int _applied_pwm = VACTROL_MAX_PWM;
    uint32_t _last_update_ms = 0;
    bool _first_tick = true;

    // Thermal latch (hysteresis 30 / 34 / 29 °C)
    bool _thermal_emergency = false;
    bool _thermal_throttle = false;
    bool _time_warned = false;
};

#endif // LIGHT_CONTROLLER_H
