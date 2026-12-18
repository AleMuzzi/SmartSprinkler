//
// Grow-light command payload for POST /light (backend -> ESP).
//
// See docs/smart_lighting_implementation.md §3.4: the growth profile and
// the seasonal rotation live server-side, the ESP only receives the
// already-resolved photoperiod window, target intensity and the
// ``autoEnabled`` fail-safe flag (false = no scheduled ignition at all).
//

#ifndef LIGHT_COMMAND_H
#define LIGHT_COMMAND_H

#include <memory>
#include <ArduinoJson.h>

#include "ICanBeDeserialized.h"

class LightCommand final : public ICanBeDeserialized {
public:
    LightCommand() = default;

    // region Getters (defaults are the fail-safe state: light off,
    // automatic ignition disabled)

    const char* get_mode() const { return mode; }                 // auto|manual|off
    bool get_auto_enabled() const { return auto_enabled; }
    float get_target_percent() const { return target_percent; }   // 0..100
    const char* get_photoperiod_start() const { return photoperiod_start; }
    const char* get_photoperiod_end() const { return photoperiod_end; }
    int get_ramp_minutes() const { return ramp_minutes; }
    bool has_override_expiry() const { return override_expiry_set; }
    // UTC epoch seconds; only valid when has_override_expiry() is true.
    uint32_t get_override_expires_at() const { return override_expires_at; }

    // endregion

    static std::shared_ptr<ICanBeDeserialized> from_json(const char *json_str, DeserializationError& error, String &error_msg);
    String getType() const override;

private:
    // Fixed buffers (not const char* into the JsonDocument): the document
    // is local to from_json and its strings would dangle afterwards.
    char mode[8] = "off";
    char photoperiod_start[6] = "00:00";
    char photoperiod_end[6] = "00:00";
    bool auto_enabled = false;
    float target_percent = 0.0f;
    int ramp_minutes = 20;
    bool override_expiry_set = false;
    uint32_t override_expires_at = 0;
};

#endif // LIGHT_COMMAND_H
