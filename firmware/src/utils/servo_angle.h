//
// Pure servo pulse-width math, shared between main.cpp and the native
// unit tests. Extracted from main.cpp so the test suites can link these
// functions without pulling in the whole firmware (which owns setup()/loop()).
//

#ifndef SERVO_ANGLE_H
#define SERVO_ANGLE_H

// Pulse bounds for the SG90-style rotary servo (microseconds).
#define SERVO_MIN_US 500
#define SERVO_MAX_US 2500

// Pulse width (µs) for ``degrees`` within [0, 180], clamped to the bounds.
int servo_degrees_to_us(float degrees);

#endif // SERVO_ANGLE_H
