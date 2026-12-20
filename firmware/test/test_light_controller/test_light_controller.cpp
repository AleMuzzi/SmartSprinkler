//
// Unit tests for the grow-light controller (spec §3.5 of
// docs/smart_lighting_implementation.md):
//
//   - inverted Vactrol mapping 0 % -> MAX_PWM, 100 % -> MIN_PWM, clamped;
//   - state sequence LIGHT_OFF -> RAMP_UP -> ACTIVE -> RAMP_DOWN -> LIGHT_OFF
//     with the tick clock injected (update(now_ms) instead of a real millis(),
//     so no test ever sleeps);
//   - autoEnabled=false (outdoor): no scheduled ignition/modulation, while a
//     manual command with targetPercent still runs;
//   - relay anti-chattering: no switch closer than
//     RELAY_MIN_SWITCH_INTERVAL_MS (deferred, never dropped);
//   - fail-safe boot: relay OFF.
//
// Each test owns a fresh controller, so the anti-chattering window of one
// test never bleeds into the next.
//

#include <Arduino.h>
#include <unity.h>
#include <cmath>

#include "arduino_mock.h"
#include "services/LightController.h"

static constexpr uint8_t RELAY_PIN = 2;
static constexpr uint8_t PWM_PIN = 4;

void setUp(void) {}
void tearDown(void) {}

static LightController::Config make_config(LightController::Mode mode,
                                           bool auto_enabled,
                                           float target_percent,
                                           uint8_t ramp_minutes) {
    LightController::Config cfg;
    cfg.mode = mode;
    cfg.auto_enabled = auto_enabled;
    cfg.target_percent = target_percent;
    cfg.photoperiod_start_min = 6 * 60;   // 06:00
    cfg.photoperiod_end_min = 22 * 60;    // 22:00
    cfg.ramp_minutes = ramp_minutes;
    return cfg;
}

// ── Pure helpers ─────────────────────────────────────────────────

void test_percent_to_pwm_bounds() {
    // Inverted drive: 0 % -> lamp off -> duty 0 (PWM MAX), 100 % -> lamp
    // full -> duty 100 % (PWM MIN). The 0 % case short-circuits to MAX so
    // "off" stays exactly off no matter how the calibration is tuned.
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM,
                          LightController::percent_to_pwm(0.0f));
    TEST_ASSERT_EQUAL_INT(0, LightController::percent_to_pwm(100.0f));
    // Out-of-range values are clamped, never wrapped.
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM,
                          LightController::percent_to_pwm(-20.0f));
    TEST_ASSERT_EQUAL_INT(0, LightController::percent_to_pwm(200.0f));
    // Mid-scale runs through the calibration curve; derive the expected
    // duty from the constants instead of hard-coding PWM counts.
    // p = 50 % is inside the band: duty = MIN + log(RATIO*0.5)/K.
    const float k = std::log(LightController::VACTROL_DIM_RATIO)
                    / (1.0f - LightController::VACTROL_DIM_MIN);
    const float duty50 = LightController::VACTROL_DIM_MIN
                         + std::log(LightController::VACTROL_DIM_RATIO * 0.5f) / k;
    const int span = LightController::VACTROL_MAX_PWM - LightController::VACTROL_MIN_PWM;
    TEST_ASSERT_EQUAL_INT(static_cast<int>(span * (1.0f - duty50) + 0.5f),
                          LightController::percent_to_pwm(50.0f));
    // p = 1 % is below the band, still on the ramp branch:
    // duty = MIN * p / (100/RATIO).
    const float p0 = 100.0f / LightController::VACTROL_DIM_RATIO;
    const float duty1 = LightController::VACTROL_DIM_MIN / p0;
    TEST_ASSERT_EQUAL_INT(static_cast<int>(span * (1.0f - duty1) + 0.5f),
                          LightController::percent_to_pwm(1.0f));
}

void test_percent_to_pwm_light_is_proportional_to_slider() {
    // The measured plant is exponential over the usable band
    // (2543 lux @ 90 % duty -> 21449 lux @ 100 %), so the curve must be its
    // inverse: recover the duty from the PWM count and check that the
    // expected relative light tracks the slider within 2 %.
    const float min = LightController::VACTROL_DIM_MIN;
    const float ratio = LightController::VACTROL_DIM_RATIO;
    const float k = std::log(ratio) / (1.0f - min);
    const int span = LightController::VACTROL_MAX_PWM - LightController::VACTROL_MIN_PWM;
    const float probes[] = {12.0f, 20.0f, 35.0f, 50.0f, 70.0f, 85.0f, 100.0f};
    for (const float p : probes) {
        const int pwm = LightController::percent_to_pwm(p);
        const float duty = 1.0f - static_cast<float>(pwm) / static_cast<float>(span);
        const float rel_light = std::exp(k * (duty - min)) / ratio;  // 0..1
        TEST_ASSERT_FLOAT_WITHIN(0.02f, p / 100.0f, rel_light);
    }
}

void test_percent_to_pwm_is_continuous_at_the_band_entry() {
    // The two branches must meet at p0 = 100/RATIO with duty = MIN, so the
    // slider never produces a jump in the drive signal.
    const float min = LightController::VACTROL_DIM_MIN;
    const float ratio = LightController::VACTROL_DIM_RATIO;
    const float k = std::log(ratio) / (1.0f - min);
    const float p0 = 100.0f / ratio;
    const float below = min * (p0 - 0.01f) / p0;
    const float above = min + std::log(ratio * (p0 + 0.01f) / 100.0f) / k;
    TEST_ASSERT_FLOAT_WITHIN(0.002f, below, above);
    // And the exact branch point must resolve to duty = MIN.
    const int span = LightController::VACTROL_MAX_PWM - LightController::VACTROL_MIN_PWM;
    const int pwm_p0 = LightController::percent_to_pwm(p0);
    TEST_ASSERT_FLOAT_WITHIN(0.002f, min,
                             1.0f - static_cast<float>(pwm_p0) / static_cast<float>(span));
}

void test_percent_to_pwm_is_monotonic_across_the_whole_slider() {
    // The lamp only answers inside the band above VACTROL_DIM_MIN, so
    // every slider step must land on its own duty value: two steps mapping
    // to the same PWM would show up as a dead spot in the dimmer.
    int prev = LightController::percent_to_pwm(0.0f);
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM, prev);
    for (int p = 1; p <= 100; ++p) {
        const int pwm = LightController::percent_to_pwm(static_cast<float>(p));
        TEST_ASSERT_TRUE(pwm < prev);  // inverted drive: strictly decreasing
        TEST_ASSERT_TRUE(pwm >= LightController::VACTROL_MIN_PWM);
        prev = pwm;
    }
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MIN_PWM, prev);
}

void test_parse_hh_mm_valid_and_invalid() {
    uint16_t minutes = 9999;
    TEST_ASSERT_TRUE(LightController::parse_hh_mm("00:00", minutes));
    TEST_ASSERT_EQUAL_UINT16(0, minutes);
    TEST_ASSERT_TRUE(LightController::parse_hh_mm("23:59", minutes));
    TEST_ASSERT_EQUAL_UINT16(1439, minutes);
    TEST_ASSERT_TRUE(LightController::parse_hh_mm("12:30", minutes));
    TEST_ASSERT_EQUAL_UINT16(750, minutes);

    TEST_ASSERT_FALSE(LightController::parse_hh_mm("24:00", minutes));
    TEST_ASSERT_FALSE(LightController::parse_hh_mm("12:60", minutes));
    TEST_ASSERT_FALSE(LightController::parse_hh_mm("1230", minutes));
    TEST_ASSERT_FALSE(LightController::parse_hh_mm("12:3", minutes));
    TEST_ASSERT_FALSE(LightController::parse_hh_mm("ab:cd", minutes));
    TEST_ASSERT_FALSE(LightController::parse_hh_mm(nullptr, minutes));
}

void test_in_photoperiod_with_midnight_wrap() {
    // 22:00 -> 06:00 wraps past midnight.
    TEST_ASSERT_TRUE(LightController::in_photoperiod(1380, 1320, 360));  // 23:00
    TEST_ASSERT_TRUE(LightController::in_photoperiod(300, 1320, 360));   // 05:00
    TEST_ASSERT_FALSE(LightController::in_photoperiod(720, 1320, 360));  // 12:00
    // Plain daytime window.
    TEST_ASSERT_TRUE(LightController::in_photoperiod(720, 360, 1320));   // 12:00
    TEST_ASSERT_FALSE(LightController::in_photoperiod(1380, 360, 1320)); // 23:00
    // start == end is an empty window: never scheduled on.
    TEST_ASSERT_FALSE(LightController::in_photoperiod(720, 720, 720));
}

// ── Fail-safe boot ───────────────────────────────────────────────

void test_boot_fail_safe_relay_off() {
    LightController light;
    light.begin(RELAY_PIN, PWM_PIN, false, nullptr);

    TEST_ASSERT_FALSE(light.relay_on());
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM, light.applied_pwm());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::LIGHT_OFF, (int)light.state());
    // Boot default: automatic ignition disabled until POST /light arrives.
    TEST_ASSERT_FALSE(light.auto_enabled());

    // Even a synced clock inside the photoperiod must not ignite it.
    light.configure(make_config(LightController::Mode::AUTO, false, 90.0f, 0));
    light.set_clock(1700000000UL, 12 * 60, true);
    light.set_temperature(25.0f);
    light.update(1000);
    light.update(60000);
    TEST_ASSERT_FALSE(light.relay_on());
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::LIGHT_OFF, (int)light.state());
}

// ── State machine sequence ───────────────────────────────────────

void test_state_sequence_off_ramp_up_active_ramp_down_off() {
    LightController light;
    light.begin(RELAY_PIN, PWM_PIN, false, nullptr);
    light.configure(make_config(LightController::Mode::AUTO, true, 80.0f, 1));
    light.set_clock(1700000000UL, 12 * 60, true);  // 12:00, inside 06:00-22:00
    light.set_temperature(25.0f);

    // Relay closes immediately, lamp output waits for the settle window.
    light.update(1000);
    TEST_ASSERT_TRUE(light.relay_on());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::RAMP_UP, (int)light.state());
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());

    // Settle done (>= 500 ms): the 1-minute ramp starts moving.
    light.update(2000);
    TEST_ASSERT_TRUE(light.relay_on());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::RAMP_UP, (int)light.state());
    TEST_ASSERT_TRUE(light.current_percent() > 0.0f);
    TEST_ASSERT_TRUE(light.current_percent() < 80.0f);

    // Ramp complete -> steady state at the target.
    light.update(70000);
    TEST_ASSERT_EQUAL_INT((int)LightController::State::ACTIVE, (int)light.state());
    TEST_ASSERT_FLOAT_WITHIN(0.01f, 80.0f, light.current_percent());
    // 80 % -> remapped duty 0.9947 -> inverted drive (PWM 22).
    TEST_ASSERT_EQUAL_INT(LightController::percent_to_pwm(80.0f), light.applied_pwm());

    // Night falls (23:00): ramp down first, open the relay only at 0 %.
    light.set_clock(1700000000UL, 23 * 60, true);
    light.update(71000);
    TEST_ASSERT_EQUAL_INT((int)LightController::State::RAMP_DOWN, (int)light.state());
    TEST_ASSERT_TRUE(light.relay_on());
    TEST_ASSERT_TRUE(light.current_percent() < 80.0f);

    light.update(300000);
    TEST_ASSERT_EQUAL_INT((int)LightController::State::RAMP_DOWN, (int)light.state());
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());
    TEST_ASSERT_TRUE(light.relay_on());  // output dark, contact not opened yet

    // The contact follows once the output has been dark for a full
    // anti-chattering window (closed at t=1000, so this tick qualifies).
    light.update(301000);
    TEST_ASSERT_EQUAL_INT((int)LightController::State::LIGHT_OFF, (int)light.state());
    TEST_ASSERT_FALSE(light.relay_on());
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM, light.applied_pwm());
}

// ── Outdoor (autoEnabled=false) ──────────────────────────────────

void test_auto_disabled_outdoor_blocks_scheduled_ignition_only() {
    LightController light;
    light.begin(RELAY_PIN, PWM_PIN, false, nullptr);
    // Backend pushed the outdoor flag: automatica sospesa.
    light.configure(make_config(LightController::Mode::AUTO, false, 90.0f, 0));
    light.set_clock(1700000000UL, 12 * 60, true);  // synced, inside the window
    light.set_temperature(25.0f);

    light.update(1000);
    light.update(60000);
    light.update(300000);
    TEST_ASSERT_FALSE(light.relay_on());
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM, light.applied_pwm());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::LIGHT_OFF, (int)light.state());

    // Manual command from the panel is NOT an automatic ignition: it runs.
    light.configure(make_config(LightController::Mode::MANUAL, false, 60.0f, 0));
    light.update(301000);
    TEST_ASSERT_TRUE(light.relay_on());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::RAMP_UP, (int)light.state());

    light.update(302000);  // settle done, ramp_minutes = 0 -> instant
    TEST_ASSERT_EQUAL_INT((int)LightController::State::ACTIVE, (int)light.state());
    TEST_ASSERT_FLOAT_WITHIN(0.01f, 60.0f, light.current_percent());
    TEST_ASSERT_TRUE(light.relay_on());
}

// ── Clock fail-safe ──────────────────────────────────────────────

void test_no_scheduled_ignition_without_synced_clock() {
    LightController light;
    light.begin(RELAY_PIN, PWM_PIN, false, nullptr);
    light.configure(make_config(LightController::Mode::AUTO, true, 90.0f, 0));
    light.set_clock(0UL, 12 * 60, false);  // NTP never synced
    light.set_temperature(25.0f);

    light.update(1000);
    light.update(60000);
    TEST_ASSERT_FALSE(light.relay_on());
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());
    TEST_ASSERT_FALSE(light.time_synced());
}

// ── Relay anti-chattering ────────────────────────────────────────

void test_relay_no_switch_inside_the_cooldown_window() {
    const uint32_t window = LightController::RELAY_MIN_SWITCH_INTERVAL_MS;
    LightController light;
    light.begin(RELAY_PIN, PWM_PIN, false, nullptr);
    light.configure(make_config(LightController::Mode::MANUAL, false, 100.0f, 0));
    light.set_temperature(25.0f);

    const uint32_t closed_at = 1000;
    light.update(closed_at);  // first switch: allowed immediately
    TEST_ASSERT_TRUE(light.relay_on());

    // Turn off half a window later: the output drops at once, the relay waits.
    light.configure(make_config(LightController::Mode::OFF, false, 0.0f, 0));
    light.update(closed_at + window / 2);
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM, light.applied_pwm());
    TEST_ASSERT_TRUE(light.relay_on());  // still inside the window

    // Window elapsed: the deferred switch goes through on the next tick.
    light.update(closed_at + window + 1);
    TEST_ASSERT_FALSE(light.relay_on());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::LIGHT_OFF, (int)light.state());
}

// ── Thermal protection ───────────────────────────────────────────

void test_thermal_emergency_kills_output_immediately() {
    const uint32_t window = LightController::RELAY_MIN_SWITCH_INTERVAL_MS;
    LightController light;
    light.begin(RELAY_PIN, PWM_PIN, false, nullptr);
    light.configure(make_config(LightController::Mode::MANUAL, false, 100.0f, 0));
    light.set_temperature(25.0f);

    const uint32_t closed_at = 1000;
    light.update(closed_at);                        // relay closes (first switch)
    light.update(closed_at + LightController::RELAY_SETTLE_MS + 100);  // -> 100 %
    TEST_ASSERT_EQUAL_INT((int)LightController::State::ACTIVE, (int)light.state());
    TEST_ASSERT_FLOAT_WITHIN(0.01f, 100.0f, light.current_percent());

    light.set_temperature(35.0f);  // >= 34 °C -> emergency off
    light.update(closed_at + window - 1);  // still inside the window
    TEST_ASSERT_TRUE(light.thermal_emergency());
    TEST_ASSERT_EQUAL_INT((int)LightController::State::EMERGENCY_OFF, (int)light.state());
    TEST_ASSERT_EQUAL_FLOAT(0.0f, light.current_percent());
    TEST_ASSERT_EQUAL_INT(LightController::VACTROL_MAX_PWM, light.applied_pwm());
    // The relay is still inside its anti-chattering window: the light output
    // is already off through the PWM, the contact follows when allowed.
    TEST_ASSERT_TRUE(light.relay_on());

    light.update(closed_at + window);  // window elapsed
    TEST_ASSERT_FALSE(light.relay_on());

    // Below the 29 °C resume threshold the latch clears.
    light.set_temperature(28.0f);
    light.update(closed_at + window + 1000);
    TEST_ASSERT_FALSE(light.thermal_emergency());
}

// ── Runner ───────────────────────────────────────────────────────

static int run_all_tests() {
    UNITY_BEGIN();
    RUN_TEST(test_percent_to_pwm_bounds);
    RUN_TEST(test_percent_to_pwm_light_is_proportional_to_slider);
    RUN_TEST(test_percent_to_pwm_is_continuous_at_the_band_entry);
    RUN_TEST(test_percent_to_pwm_is_monotonic_across_the_whole_slider);
    RUN_TEST(test_parse_hh_mm_valid_and_invalid);
    RUN_TEST(test_in_photoperiod_with_midnight_wrap);
    RUN_TEST(test_boot_fail_safe_relay_off);
    RUN_TEST(test_state_sequence_off_ramp_up_active_ramp_down_off);
    RUN_TEST(test_auto_disabled_outdoor_blocks_scheduled_ignition_only);
    RUN_TEST(test_no_scheduled_ignition_without_synced_clock);
    RUN_TEST(test_relay_no_switch_inside_the_cooldown_window);
    RUN_TEST(test_thermal_emergency_kills_output_immediately);
    return UNITY_END();
}

#ifdef ARDUINO
// Target build (pio test -e esp32): the Arduino core calls setup()/loop().
void setup() {
    delay(1000);  // give the serial monitor / test runner time to attach
    run_all_tests();
}

void loop() {
    delay(100);
}
#else
// Host build (pio test -e native): Unity is driven straight from main().
int main() {
    return run_all_tests();
}
#endif
