#include "light_command.h"

#include <memory>
#include <cstring>

namespace {

// "HH:MM" with zero-padded 24h fields, e.g. "04:47".
bool valid_hh_mm(const char* text) {
    if (text == nullptr || strlen(text) != 5 || text[2] != ':') {
        return false;
    }
    for (int i = 0; i < 5; i++) {
        if (i == 2) continue;
        if (text[i] < '0' || text[i] > '9') return false;
    }
    const int hour = (text[0] - '0') * 10 + (text[1] - '0');
    const int minute = (text[3] - '0') * 10 + (text[4] - '0');
    return hour <= 23 && minute <= 59;
}

bool valid_mode(const char* text) {
    return text != nullptr &&
           (strcmp(text, "auto") == 0 || strcmp(text, "manual") == 0 ||
            strcmp(text, "off") == 0);
}

// Bounded copy that works the same on newlib (strlcpy) and host builds.
void copy_field(char* dst, size_t dst_size, const char* src) {
    size_t i = 0;
    for (; i + 1 < dst_size && src[i] != '\0'; i++) {
        dst[i] = src[i];
    }
    dst[i] = '\0';
}

} // namespace

std::shared_ptr<ICanBeDeserialized> LightCommand::from_json(const char *json_str, DeserializationError& error, String &error_msg) {
    JsonDocument doc;
    error = deserializeJson(doc, json_str);

    if (error) {
        return nullptr;
    }

    auto command = std::make_shared<LightCommand>();

    const char* mode_value = doc["mode"] | "off";
    if (!valid_mode(mode_value)) {
        error = DeserializationError::InvalidInput;
        error_msg = "Invalid 'mode' value: must be auto|manual|off";
        return nullptr;
    }
    copy_field(command->mode, sizeof(command->mode), mode_value);

    command->auto_enabled = doc["autoEnabled"] | false;

    // Intensity is clamped, not rejected: the backend already validates
    // 0..100 and a slightly out-of-range value must never crash the ramp.
    float target = doc["targetPercent"] | 0.0f;
    if (target < 0.0f) target = 0.0f;
    if (target > 100.0f) target = 100.0f;
    command->target_percent = target;

    const char* start_value = doc["photoperiodStart"] | "00:00";
    if (!valid_hh_mm(start_value)) {
        error = DeserializationError::InvalidInput;
        error_msg = "Invalid 'photoperiodStart' value: expected HH:MM";
        return nullptr;
    }
    copy_field(command->photoperiod_start, sizeof(command->photoperiod_start), start_value);

    const char* end_value = doc["photoperiodEnd"] | "00:00";
    if (!valid_hh_mm(end_value)) {
        error = DeserializationError::InvalidInput;
        error_msg = "Invalid 'photoperiodEnd' value: expected HH:MM";
        return nullptr;
    }
    copy_field(command->photoperiod_end, sizeof(command->photoperiod_end), end_value);

    int ramp = doc["rampMinutes"] | 20;
    if (ramp < 0) ramp = 0;
    if (ramp > 240) ramp = 240;
    command->ramp_minutes = ramp;

    // Optional: epoch seconds after which a manual override must fall back
    // to the automatic behaviour (defence in depth: the backend already
    // expires overrides server-side and re-sends the config).
    if (!doc["overrideExpiresAt"].isNull()) {
        const long long expiry = doc["overrideExpiresAt"].as<long long>();
        if (expiry > 0) {
            command->override_expiry_set = true;
            command->override_expires_at = static_cast<uint32_t>(expiry);
        }
    }

    return command;
}

String LightCommand::getType() const {
    return "LightCommand";
}
