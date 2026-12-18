//
// Minimal Arduino core shim for the native (host) test builds.
//
// `pio test -e native` compiles the real firmware sources against
// test/arduino_mock.h instead of the ESP32 core, so the light-controller
// suite can actually be executed without a board attached. On a real
// target build this file is never used: the ESP32 core's <Arduino.h> is
// found first in the framework include path.
//
#pragma once

#include <stdint.h>

#include "arduino_mock.h"  // resolved through the test/ include path

// LEDC PWM API (ESP32-only in the real core): no-op doubles. The mock
// tracks duty through LightController's own applied_pwm() introspection.
inline void ledcSetup(uint8_t /*channel*/, double /*freq_hz*/, uint8_t /*resolution_bits*/) {}
inline void ledcAttachPin(uint8_t /*pin*/, uint8_t /*channel*/) {}
inline void ledcWrite(uint8_t /*channel*/, uint32_t /*duty*/) {}
