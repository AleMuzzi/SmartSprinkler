#include "LightController.h"

#include <Arduino.h>
#include <cmath>
#include <cstring>
#include <cstdio>

// ── Pure helpers ─────────────────────────────────────────────────

int LightController::percent_to_pwm(const float percent) {
    float p = percent;
    if (p < 0.0f) p = 0.0f;
    if (p > 100.0f) p = 100.0f;
    // 0 % is a hard "LED off" (duty 0), not the bottom of the calibrated
    // band: night/off must stay dark even if the calibration is tuned low.
    if (p == 0.0f) {
        return VACTROL_MAX_PWM;
    }
    // Inverted Vactrol: logical duty 1.0 -> lamp 100 %, duty 0 -> lamp 0 %.
    //
    // Measured plant (spec §3.2): the lamp stays at its minimum output for
    // every duty up to VACTROL_DIM_MIN (90 %) and then grows exponentially
    // over the last 10 % of duty (8.433x from 90 % to 100 %). Map the
    // slider with the inverse exponential so the light is proportional to
    // the slider instead of exploding in the last few percent:
    //     p <  P0  : duty = MIN * p / P0              (ramp into the band)
    //     p >= P0  : duty = MIN + log(RATIO * p/100) / K
    // with P0 = 100/RATIO and K = log(RATIO)/(1-MIN).
    // Both branches give exactly MIN at p = P0, and p = 100 gives 1.0.
    const float k = std::log(VACTROL_DIM_RATIO) / (1.0f - VACTROL_DIM_MIN);
    const float p0 = 100.0f / VACTROL_DIM_RATIO;
    const float duty = (p < p0)
                           ? VACTROL_DIM_MIN * p / p0
                           : VACTROL_DIM_MIN + std::log(VACTROL_DIM_RATIO * p / 100.0f) / k;
    const float span = static_cast<float>(VACTROL_MAX_PWM - VACTROL_MIN_PWM);
    const float raw = static_cast<float>(VACTROL_MAX_PWM) - duty * span;
    return static_cast<int>(raw + 0.5f);
}

bool LightController::parse_hh_mm(const char* text, uint16_t& minutes_out) {
    if (text == nullptr || strlen(text) != 5 || text[2] != ':') {
        return false;
    }
    for (int i = 0; i < 5; i++) {
        if (i == 2) continue;
        if (text[i] < '0' || text[i] > '9') return false;
    }
    const int hour = (text[0] - '0') * 10 + (text[1] - '0');
    const int minute = (text[3] - '0') * 10 + (text[4] - '0');
    if (hour > 23 || minute > 59) return false;
    minutes_out = static_cast<uint16_t>(hour * 60 + minute);
    return true;
}

bool LightController::in_photoperiod(const uint16_t now_min, const uint16_t start_min, const uint16_t end_min) {
    if (start_min == end_min) {
        return false;  // empty window: never scheduled on
    }
    if (start_min < end_min) {
        return now_min >= start_min && now_min < end_min;
    }
    // Wraps past midnight (e.g. 22:00 -> 06:00).
    return now_min >= start_min || now_min < end_min;
}

// ── Lifecycle ────────────────────────────────────────────────────

void LightController::begin(const uint8_t relay_pin, const uint8_t pwm_pin, const bool relay_active_low, LogFn log_fn) {
    _relay_pin = relay_pin;
    _pwm_pin = pwm_pin;
    _relay_active_low = relay_active_low;
    _log_fn = log_fn;

    // Fail-safe boot: relay OFF, PWM at lamp-off (255 = 0 %).
    pinMode(_relay_pin, OUTPUT);
    digitalWrite(_relay_pin, _relay_active_low ? HIGH : LOW);  // OFF
    _relay_on = false;
    _relay_switched_once = false;

    // LEDC PWM for the Vactrol drive (channel shared with nothing: the
    // rotary servo owns channel 0, this takes channel 2 -> timer 1).
    ledcSetup(PWM_CHANNEL, PWM_FREQ_HZ, PWM_RESOLUTION_BITS);
    ledcAttachPin(_pwm_pin, PWM_CHANNEL);
    _applied_pwm = VACTROL_MAX_PWM;
    ledcWrite(PWM_CHANNEL, _applied_pwm);

    _log("warn", "light_boot", "lighting controller boot: relay OFF, auto disabled until backend config");
}

// ── Inputs ───────────────────────────────────────────────────────

void LightController::set_clock(const uint32_t epoch_sec, const uint16_t local_minutes, const bool time_synced) {
    _epoch_sec = epoch_sec;
    _local_minutes = local_minutes;
    _time_synced = time_synced;
}

void LightController::set_temperature(const float celsius) {
    _temperature = celsius;
}

bool LightController::configure(const Config& cfg) {
    const bool changed =
        cfg.mode != _cfg.mode ||
        cfg.auto_enabled != _cfg.auto_enabled ||
        cfg.target_percent != _cfg.target_percent ||
        cfg.photoperiod_start_min != _cfg.photoperiod_start_min ||
        cfg.photoperiod_end_min != _cfg.photoperiod_end_min ||
        cfg.ramp_minutes != _cfg.ramp_minutes ||
        cfg.has_override_expiry != _cfg.has_override_expiry ||
        cfg.override_expires_epoch != _cfg.override_expires_epoch;
    _cfg = cfg;
    return changed;
}

// ── Thermal guard ────────────────────────────────────────────────

void LightController::_apply_thermal(float& target) {
    if (_temperature < 0.0f) {
        return;  // unknown reading: no protection, no false trips
    }
    if (!_thermal_emergency && _temperature >= THERMAL_EMERGENCY_C) {
        _thermal_emergency = true;
        _thermal_throttle = false;
        char msg[96];
        snprintf(msg, sizeof(msg), "emergency OFF: %.1f C >= %.0f C", _temperature, THERMAL_EMERGENCY_C);
        _log("error", "light_emergency_off", msg);
    } else if (_thermal_emergency && _temperature <= THERMAL_RESUME_C) {
        _thermal_emergency = false;
        char msg[96];
        snprintf(msg, sizeof(msg), "emergency cleared: %.1f C <= %.0f C", _temperature, THERMAL_RESUME_C);
        _log("warn", "light_emergency_cleared", msg);
    }

    if (!_thermal_emergency) {
        if (!_thermal_throttle && _temperature >= THERMAL_DERATING_START_C) {
            _thermal_throttle = true;
            char msg[96];
            snprintf(msg, sizeof(msg), "derating to 50%%: %.1f C >= %.0f C", _temperature, THERMAL_DERATING_START_C);
            _log("warn", "light_thermal_throttle", msg);
        } else if (_thermal_throttle && _temperature <= THERMAL_RESUME_C) {
            _thermal_throttle = false;
            _log("info", "light_thermal_throttle_cleared", "derating cleared");
        }
    }

    if (_thermal_emergency) {
        target = 0.0f;
    } else if (_thermal_throttle && target > 50.0f) {
        target = 50.0f;
    }
}

// ── Desired intensity ────────────────────────────────────────────

float LightController::_desired_percent() const {
    // Manual override expiry (defence in depth: the backend already
    // expires overrides server-side and re-sends the config).
    if (_cfg.has_override_expiry && _time_synced && _epoch_sec > _cfg.override_expires_epoch) {
        return 0.0f;
    }
    switch (_cfg.mode) {
        case Mode::OFF:
            return 0.0f;
        case Mode::MANUAL:
            return _cfg.target_percent;
        case Mode::AUTO:
        default:
            if (!_cfg.auto_enabled || !_time_synced) {
                return 0.0f;  // outdoor / unsynced: never scheduled on
            }
            return in_photoperiod(_local_minutes, _cfg.photoperiod_start_min, _cfg.photoperiod_end_min)
                       ? _cfg.target_percent
                       : 0.0f;
    }
}

// ── Relay / PWM helpers ──────────────────────────────────────────

void LightController::_write_pwm(const int pwm) {
    if (pwm == _applied_pwm) return;
    _applied_pwm = pwm;
    ledcWrite(PWM_CHANNEL, pwm);
}

bool LightController::_set_relay(const bool on, const uint32_t now_ms) {
    if (on == _relay_on) return true;
    if (_relay_switched_once && (now_ms - _last_relay_switch_ms) < RELAY_MIN_SWITCH_INTERVAL_MS) {
        return false;  // anti-chattering: caller retries on the next tick
    }
    digitalWrite(_relay_pin, (on != _relay_active_low) ? HIGH : LOW);
    _relay_on = on;
    _relay_switched_once = true;
    _last_relay_switch_ms = now_ms;
    _relay_closed_ms = now_ms;
    return true;
}

void LightController::_enter_state(const State next, const uint32_t now_ms) {
    if (next == _machine_state) return;
    _machine_state = next;
    const char* name = nullptr;
    switch (next) {
        case State::LIGHT_OFF: name = "LIGHT_OFF"; break;
        case State::RAMP_UP: name = "RAMP_UP"; break;
        case State::ACTIVE: name = "ACTIVE"; break;
        case State::RAMP_DOWN: name = "RAMP_DOWN"; break;
        case State::THERMAL_THROTTLE: name = "THERMAL_THROTTLE"; break;
        case State::EMERGENCY_OFF: name = "EMERGENCY_OFF"; break;
    }
    char msg[80];
    snprintf(msg, sizeof(msg), "state -> %s (%.1f%%)", name, _current_percent);
    _log("info", "light_state", msg);
}

LightController::State LightController::_reported_state() const {
    if (_thermal_emergency) return State::EMERGENCY_OFF;
    if (_thermal_throttle) return State::THERMAL_THROTTLE;
    return _machine_state;
}

// ── State machine ────────────────────────────────────────────────

void LightController::update(const uint32_t now_ms) {
    uint32_t dt_ms = 0;
    if (_first_tick) {
        _first_tick = false;
    } else {
        dt_ms = now_ms - _last_update_ms;  // unsigned: handles wrap
    }
    _last_update_ms = now_ms;

    // Fail-safe bookkeeping: warn once while automatic ignition is
    // suppressed because the clock never synced (spec §1).
    if (!_time_synced && _cfg.mode == Mode::AUTO && _cfg.auto_enabled) {
        if (!_time_warned) {
            _time_warned = true;
            _log("warn", "light_time_unsynced", "clock not synced: scheduled ignition suppressed");
        }
    } else {
        _time_warned = false;
    }

    float desired = _desired_percent();
    _apply_thermal(desired);
    _desired_target = desired;

    // Thermal emergency: kill the light immediately (no ramp). The relay
    // follows as soon as the anti-chattering window allows it.
    if (_thermal_emergency) {
        _current_percent = 0.0f;
        _write_pwm(VACTROL_MAX_PWM);
        _set_relay(false, now_ms);
        _enter_state(State::EMERGENCY_OFF, now_ms);
        return;
    }

    // ── Light wanted: close relay, settle, ramp toward target ─────
    if (desired > 0.0f) {
        if (!_relay_on) {
            if (!_set_relay(true, now_ms)) {
                return;  // anti-chattering cooldown: retry next tick
            }
        }
        if ((now_ms - _relay_closed_ms) < RELAY_SETTLE_MS) {
            _enter_state(State::RAMP_UP, now_ms);  // settle is part of RAMP_UP
            return;
        }

        const uint8_t ramp_min = _cfg.ramp_minutes;
        if (ramp_min == 0 || dt_ms == 0) {
            _current_percent = desired;
        } else {
            const float rate = 100.0f / (static_cast<float>(ramp_min) * 60.0f * 1000.0f);
            const float step = rate * static_cast<float>(dt_ms);
            if (_current_percent < desired) {
                _current_percent += step;
                if (_current_percent > desired) _current_percent = desired;
            } else if (_current_percent > desired) {
                _current_percent -= step;
                if (_current_percent < desired) _current_percent = desired;
            }
        }
        _write_pwm(percent_to_pwm(_current_percent));

        State next;
        if (_thermal_throttle) {
            next = State::THERMAL_THROTTLE;
        } else if (_current_percent + 0.01f < desired) {
            next = State::RAMP_UP;
        } else if (_current_percent - 0.01f > desired) {
            next = State::RAMP_DOWN;
        } else {
            next = State::ACTIVE;
        }
        _enter_state(next, now_ms);
        return;
    }

    // ── Light not wanted: ramp to 0 first, then open the relay ────
    if (_current_percent > 0.0f) {
        const uint8_t ramp_min = _cfg.ramp_minutes;
        if (ramp_min == 0 || dt_ms == 0) {
            _current_percent = 0.0f;
        } else {
            const float rate = 100.0f / (static_cast<float>(ramp_min) * 60.0f * 1000.0f);
            const float step = rate * static_cast<float>(dt_ms);
            _current_percent -= step;
            if (_current_percent < 0.0f) _current_percent = 0.0f;
        }
        _write_pwm(percent_to_pwm(_current_percent));
        _enter_state(State::RAMP_DOWN, now_ms);
        return;
    }

    _write_pwm(VACTROL_MAX_PWM);
    _set_relay(false, now_ms);  // deferred by anti-chattering if needed
    _enter_state(State::LIGHT_OFF, now_ms);
}

// ── Introspection ────────────────────────────────────────────────

const char* LightController::state_name() const {
    switch (state()) {
        case State::LIGHT_OFF: return "LIGHT_OFF";
        case State::RAMP_UP: return "RAMP_UP";
        case State::ACTIVE: return "ACTIVE";
        case State::RAMP_DOWN: return "RAMP_DOWN";
        case State::THERMAL_THROTTLE: return "THERMAL_THROTTLE";
        case State::EMERGENCY_OFF: return "EMERGENCY_OFF";
    }
    return "UNKNOWN";
}

const char* LightController::mode_name() const {
    switch (_cfg.mode) {
        case Mode::AUTO: return "auto";
        case Mode::MANUAL: return "manual";
        case Mode::OFF: return "off";
    }
    return "off";
}

void LightController::_log(const char* level, const char* event, const char* message) {
    if (_log_fn != nullptr) {
        _log_fn(level, event, message);
    }
}
