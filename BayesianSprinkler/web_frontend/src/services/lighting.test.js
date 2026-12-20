import { test } from 'node:test'
import assert from 'node:assert/strict'

import {
  PROFILE_META,
  profileLabel,
  stateLabel,
  isAutoSuppressed,
  autoSuppressedBanner,
  AUTO_SUPPRESSED_BANNER,
  overrideExpired,
  overrideSecondsLeft,
  validateLightingForm,
  mapLightHistory,
} from './lighting.js'

// ── Profile labels (spec §5: etichette dei 3 profili) ──────────────────

test('the three growth profiles expose Italian labels and ranges', () => {
  assert.equal(Object.keys(PROFILE_META).length, 3)
  assert.equal(profileLabel('ADULT_VEGETATIVE'), 'Crescita / Mantenimento')
  assert.equal(profileLabel('FLOWERING_FRUITING'), 'Fioritura e frutti')
  assert.equal(profileLabel('OVERWINTERING'), 'Svernamento')
  // Unknown ids degrade to the raw value instead of crashing the panel.
  assert.equal(profileLabel('SOMETHING_ELSE'), 'SOMETHING_ELSE')
  assert.equal(profileLabel(undefined), '—')
})

// ── Outdoor banner (spec §5: banner "automatica sospesa") ──────────────

test('autoSuppressed banner appears for the outdoor position only', () => {
  assert.equal(isAutoSuppressed({ autoSuppressed: true, useLocation: 'indoor' }), true)
  assert.equal(isAutoSuppressed({ autoSuppressed: false, useLocation: 'outdoor' }), true)
  assert.equal(isAutoSuppressed({ autoSuppressed: false, useLocation: 'indoor' }), false)
  assert.equal(isAutoSuppressed(null), false)

  assert.equal(autoSuppressedBanner({ useLocation: 'outdoor' }), AUTO_SUPPRESSED_BANNER)
  assert.match(AUTO_SUPPRESSED_BANNER, /all'aperto/)
  assert.equal(autoSuppressedBanner({ useLocation: 'indoor' }), null)
  assert.equal(autoSuppressedBanner(undefined), null)
})

// ── State → label (spec §5: stato ciclo) ───────────────────────────────

test('machine states map to readable Italian labels', () => {
  assert.equal(stateLabel({ state: 'emergency_off' }), 'Protezione termica')
  assert.equal(stateLabel({ state: 'thermal_throttle' }), 'Derating termico')
  assert.equal(stateLabel({ state: 'override' }), 'Comando manuale')
  assert.equal(stateLabel({ state: 'suspended' }), 'Automatica sospesa')
  assert.equal(stateLabel({ state: 'active' }), 'Accesa — fotoperiodo')
  assert.equal(stateLabel({ state: 'off' }), 'Notte — fuori fotoperiodo')
  assert.equal(stateLabel({}), '—')
  assert.equal(stateLabel(null), '—')
})

// ── Override expiry (spec §5: scadenza override) ───────────────────────

test('override expiry is evaluated against an injected clock', () => {
  const now = Date.parse('2026-06-01T12:00:00Z')
  const live = { on: true, percent: 60, expiresAt: '2026-06-01T12:05:00Z' }
  const dead = { on: true, percent: 60, expiresAt: '2026-06-01T11:59:00Z' }
  const forever = { on: true, percent: 60, expiresAt: null }

  assert.equal(overrideExpired(live, now), false)
  assert.equal(overrideExpired(dead, now), true)
  assert.equal(overrideExpired(forever, now), false)
  assert.equal(overrideExpired(null, now), false)
  // A malformed timestamp must never fake an expiry.
  assert.equal(overrideExpired({ expiresAt: 'not-a-date' }, now), false)

  assert.equal(overrideSecondsLeft(live, now), 300)
  assert.equal(overrideSecondsLeft(dead, now), 0)
  assert.equal(overrideSecondsLeft(forever, now), null)
})

// ── Settings form validation (spec §5: validazione form) ───────────────

test('a complete illumination form produces a coerced config payload', () => {
  const { valid, errors, payload } = validateLightingForm({
    useLocation: 'indoor',
    profile_mode: 'manual',
    profile: 'FLOWERING_FRUITING',
    photoperiod_start: '08:30',
    photoperiod_hours: 15,
    ramp_minutes: '20',
    temp_derating_start_c: 30,
    temp_emergency_c: 34,
    temp_resume_c: 29,
    driver_max_percent: 100,
  })

  assert.equal(valid, true)
  assert.deepEqual(errors, {})
  assert.equal(payload.profile_mode, 'manual')
  assert.equal(payload.profile, 'FLOWERING_FRUITING')
  assert.equal(payload.photoperiod_start, '08:30')
  // Numbers stay numbers: the API answers 422 on stringified values.
  assert.equal(payload.ramp_minutes, 20)
  assert.equal(typeof payload.ramp_minutes, 'number')
  assert.equal(payload.temp_emergency_c, 34)
})

test('invalid values are rejected with a message per field', () => {
  const bad = validateLightingForm({
    useLocation: 'balcony',
    profile_mode: 'manual',
    profile: undefined,
    photoperiod_start: '25:99',
    photoperiod_hours: 40,
    ramp_minutes: 0,
  })

  assert.equal(bad.valid, false)
  assert.match(bad.errors.useLocation, /indoor/)
  assert.match(bad.errors.profile, /profilo/)
  assert.match(bad.errors.photoperiod_start, /HH:MM/)
  assert.match(bad.errors.photoperiod_hours, /1 e 24/)
  assert.match(bad.errors.ramp_minutes, /1 e 240/)
  // None of the invalid fields may leak into the payload.
  assert.equal('profile' in bad.payload, false)
  assert.equal('photoperiod_start' in bad.payload, false)
  assert.equal('photoperiod_hours' in bad.payload, false)
  assert.equal('ramp_minutes' in bad.payload, false)
  assert.equal('useLocation' in bad.payload, false)

  // Auto mode does not require a profile selection.
  const auto = validateLightingForm({ profile_mode: 'auto', profile: undefined })
  assert.equal(auto.valid, true)
  assert.equal(auto.payload.profile_mode, 'auto')
  assert.equal('profile' in auto.payload, false)
})

test('thermal thresholds must keep the hysteresis ordering', () => {
  const ordered = validateLightingForm({
    temp_resume_c: 29,
    temp_derating_start_c: 30,
    temp_emergency_c: 34,
  })
  assert.equal(ordered.valid, true)

  const swapped = validateLightingForm({
    temp_resume_c: 35,
    temp_derating_start_c: 30,
    temp_emergency_c: 34,
  })
  assert.equal(swapped.valid, false)
  assert.match(swapped.errors.temp_resume_c, /ordinate/)

  // Missing thresholds (not yet loaded) must not invent an ordering error.
  const empty = validateLightingForm({})
  assert.equal(empty.valid, true)
  assert.deepEqual(empty.payload, {})
})

// ── History → series (spec §5: serie "intensità %") ────────────────────

test('light history rows map onto the shared chart grid', () => {
  const points = mapLightHistory([
    { timestamp: '2026-06-01 12:00:00', currentPercent: 80, targetPercent: 80, relay: true, mode: 'auto', profile: 'ADULT_VEGETATIVE' },
    { timestamp: '2026-06-01 13:00:00', currentPercent: 0, targetPercent: 0, relay: false, mode: 'auto', profile: 'ADULT_VEGETATIVE' },
    { timestamp: null, currentPercent: 10 },
    null,
    { timestamp: '2026-06-01 14:00:00', currentPercent: 'not-a-number' },
  ])

  assert.equal(points.length, 3)
  assert.equal(points[0].light_current, 80)
  assert.equal(points[0].light_target, 80)
  assert.equal(points[0].light_relay, true)
  assert.equal(points[1].light_current, 0)
  // Malformed numeric fields become gaps, not NaN on the axis.
  assert.equal(points[2].light_current, null)
  assert.deepEqual(mapLightHistory(null), [])
  assert.deepEqual(mapLightHistory(undefined), [])
})
