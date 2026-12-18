// Pure helpers for the grow-light UI (docs/smart_lighting_implementation.md §5).
//
// Everything here is side-effect free so it can be unit-tested with the
// same `node --test` runner used by health.test.js — no DOM, no fetch.

// ── Growth profiles (spec §4.1) ────────────────────────────────────────

export const PROFILE_META = {
  ADULT_VEGETATIVE: {
    label: 'Crescita / Mantenimento',
    intensity: '75–85 %',
    photoperiod: '14–16 h',
    hint: 'Standard di crescita e mantenimento',
  },
  FLOWERING_FRUITING: {
    label: 'Fioritura e frutti',
    intensity: '85–100 %',
    photoperiod: '14–16 h',
    hint: 'Spinge allegagione e maturazione dei frutti',
  },
  OVERWINTERING: {
    label: 'Svernamento',
    intensity: '40–60 %',
    photoperiod: '10–12 h',
    hint: 'Passa l’inverno senza stress né spreco di corrente',
  },
}

export const PROFILE_NAMES = Object.keys(PROFILE_META)

export function profileLabel(profile) {
  return PROFILE_META[profile]?.label || profile || '—'
}

// ── Modes & state ──────────────────────────────────────────────────────

export const LIGHT_MODES = [
  { value: 'auto', label: 'Automatica', icon: '☀️' },
  { value: 'manual', label: 'Manuale', icon: '🖐️' },
  { value: 'off', label: 'Spenta', icon: '⛔' },
]

export function modeLabel(mode) {
  return LIGHT_MODES.find((m) => m.value === mode)?.label || 'Automatica'
}

// Italian label for the machine state reported by GET /api/lighting/status.
export function stateLabel(status) {
  switch (status?.state) {
    case 'emergency_off':
      return 'Protezione termica'
    case 'thermal_throttle':
      return 'Derating termico'
    case 'override':
      return 'Comando manuale'
    case 'suspended':
      return 'Automatica sospesa'
    case 'active':
      return 'Accesa — fotoperiodo'
    case 'off':
      return 'Notte — fuori fotoperiodo'
    default:
      return '—'
  }
}

// ── Outdoor suppression (spec §4.2) ────────────────────────────────────

export function isAutoSuppressed(status) {
  if (!status) return false
  return Boolean(status.autoSuppressed) || status.useLocation === 'outdoor'
}

export const AUTO_SUPPRESSED_BANNER =
  "Automatica sospesa — all'aperto c'è già la luce del sole"

// null when the automatic side is running (the banner is simply absent).
export function autoSuppressedBanner(status) {
  return isAutoSuppressed(status) ? AUTO_SUPPRESSED_BANNER : null
}

// ── Override (spec §4.5) ───────────────────────────────────────────────

// ``nowMs`` is injected so the expiry check is deterministic in tests.
export function overrideExpired(override, nowMs = Date.now()) {
  if (!override || !override.expiresAt) return false
  const at = Date.parse(override.expiresAt)
  if (Number.isNaN(at)) return false
  return nowMs >= at
}

// Seconds left before the override drops back to automatic (null = never).
export function overrideSecondsLeft(override, nowMs = Date.now()) {
  if (!override || !override.expiresAt) return null
  const at = Date.parse(override.expiresAt)
  if (Number.isNaN(at)) return null
  return Math.max(0, Math.round((at - nowMs) / 1000))
}

// ── Settings form (spec §4.4 / §4.5) ───────────────────────────────────

const HH_MM = /^([01]\d|2[0-3]):[0-5]\d$/

// Validates the illumination block and builds the POST /api/lighting/config
// payload. Returns {valid, errors, payload}; numbers are coerced so the
// payload never carries strings (the API answers 422 on those).
export function validateLightingForm(form) {
  const errors = {}
  const payload = {}

  if (form.useLocation !== undefined && form.useLocation !== null) {
    if (form.useLocation !== 'indoor' && form.useLocation !== 'outdoor') {
      errors.useLocation = 'Posizione non valida (indoor | outdoor)'
    } else {
      payload.useLocation = form.useLocation
    }
  }

  const mode = form.profile_mode
  if (mode !== undefined && mode !== null) {
    if (mode !== 'auto' && mode !== 'manual') {
      errors.profile_mode = 'Modalità profilo non valida (auto | manual)'
    } else {
      payload.profile_mode = mode
      if (mode === 'manual') {
        const profile = form.profile
        if (!PROFILE_NAMES.includes(profile)) {
          errors.profile = 'Seleziona un profilo di crescita'
        } else {
          payload.profile = profile
        }
      }
    }
  }

  if (form.photoperiod_start !== undefined && form.photoperiod_start !== null && form.photoperiod_start !== '') {
    if (!HH_MM.test(String(form.photoperiod_start))) {
      errors.photoperiod_start = 'Orario nel formato HH:MM (es. 08:00)'
    } else {
      payload.photoperiod_start = form.photoperiod_start
    }
  }

  const numeric = [
    ['photoperiod_hours', 1, 24],
    ['ramp_minutes', 1, 240],
    ['temp_derating_start_c', 0, 100],
    ['temp_emergency_c', 0, 100],
    ['temp_resume_c', 0, 100],
    ['driver_max_percent', 0, 100],
  ]
  for (const [key, min, max] of numeric) {
    const raw = form[key]
    if (raw === undefined || raw === null || raw === '') continue
    const value = Number(raw)
    if (!Number.isFinite(value) || value < min || value > max) {
      errors[key] = `Valore tra ${min} e ${max}`
      continue
    }
    payload[key] = value
  }

  // Thermal hysteresis must be ordered: resume < derating start < emergency.
  // Checked only when all three values are actually present (missing fields
  // must not read as 0 and invent an ordering error).
  const present = (key) => {
    const raw = form[key]
    if (raw === undefined || raw === null || raw === '') return NaN
    return Number(raw)
  }
  const resume = present('temp_resume_c')
  const start = present('temp_derating_start_c')
  const emergency = present('temp_emergency_c')
  if (Number.isFinite(resume) && Number.isFinite(start) && Number.isFinite(emergency)) {
    if (!(resume < start && start < emergency)) {
      errors.temp_resume_c = 'Servono soglie ordinate: ripresa < derating < emergenza'
    }
  }

  return { valid: Object.keys(errors).length === 0, errors, payload }
}

// ── History → chart series (spec §5.4) ─────────────────────────────────

// Maps GET /api/lighting/history rows onto the shared timestamp grid used
// by ChartsView. Rows without a usable timestamp are dropped; the numeric
// fields are coerced so recharts never sees strings.
export function mapLightHistory(history) {
  if (!Array.isArray(history)) return []
  const points = []
  for (const row of history) {
    if (!row || row.timestamp == null) continue
    const current = Number(row.currentPercent)
    const target = Number(row.targetPercent)
    points.push({
      timestamp: row.timestamp,
      light_current: Number.isFinite(current) ? current : null,
      light_target: Number.isFinite(target) ? target : null,
      light_relay: Boolean(row.relay),
      light_mode: row.mode || null,
      light_profile: row.profile || null,
    })
  }
  return points
}
