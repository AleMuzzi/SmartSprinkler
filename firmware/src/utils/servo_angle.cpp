#include "servo_angle.h"

int servo_degrees_to_us(const float degrees) {
    const float clamped = degrees < 0.0f ? 0.0f : (degrees > 180.0f ? 180.0f : degrees);
    const float range_us = SERVO_MAX_US - SERVO_MIN_US;
    return SERVO_MIN_US + static_cast<int>((clamped / 180.0f) * range_us);
}
