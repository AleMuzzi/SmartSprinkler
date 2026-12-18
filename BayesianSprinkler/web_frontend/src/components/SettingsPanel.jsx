import React, { useState, useEffect } from 'react'
import { loadSettings, saveSettings } from '../services/settings.js'
import {
  fetchServiceConfig,
  setServicePaused,
  setWateringMode as persistWateringMode,
  parseWateringPlan,
  fetchLightingStatus,
  setLightingConfig,
  PLANTS,
} from '../services/api.js'
import { PROFILE_META, PROFILE_NAMES, validateLightingForm } from '../services/lighting.js'
import { requestNotificationPermission } from '../services/browserNotifications.js'
import { LOCATION_OPTIONS, WATERING_OPTIONS, THEME_OPTIONS } from './setupOptions.js'

// Server-owned illumination block (POST /api/lighting/config, spec §4.4).
// Empty photoperiod_start means "solar noon" (the backend default).
const LIGHT_DEFAULTS = {
  profile_mode: 'auto',
  profile: 'ADULT_VEGETATIVE',
  photoperiod_start: '',
  photoperiod_hours: 15,
  ramp_minutes: 20,
  temp_derating_start_c: 30,
  temp_emergency_c: 34,
  temp_resume_c: 29,
  driver_max_percent: 100,
}

export function SettingsPanel({ onSave }) {
  const [espUrl, setEspUrl] = useState('')
  const [bayesianUrl, setBayesianUrl] = useState('')
  const [pollingInterval, setPollingInterval] = useState(2000)
  const [useLocation, setUseLocation] = useState('indoor')
  const [wateringMode, setWateringMode] = useState('automatic')
  const [theme, setTheme] = useState('system')
  const [saved, setSaved] = useState(false)
  const [servicePaused, setServicePausedState] = useState(false)
  const [serviceLoading, setServiceLoading] = useState(false)
  const [serviceError, setServiceError] = useState(null)
  // Value actually persisted on the server — the watering mode is owned by
  // the backend, not by localStorage.
  const [serverMode, setServerMode] = useState('automatic')
  const [modeError, setModeError] = useState(null)
  // Per-plant plan used by the "custom" mode: {plantId: 'automatic'|'notification'}.
  const [serverPlan, setServerPlan] = useState({})
  const [wateringPlan, setWateringPlan] = useState({})
  // Illumination block: fetched from the server (source of truth) and
  // pushed back on save; ``lightBaseline`` powers the change detection.
  const [light, setLight] = useState(LIGHT_DEFAULTS)
  const [lightBaseline, setLightBaseline] = useState(LIGHT_DEFAULTS)
  const [lightBaselineLocation, setLightBaselineLocation] = useState('indoor')
  const [lightError, setLightError] = useState(null)

  useEffect(() => {
    const s = loadSettings()
    setEspUrl(s.espUrl)
    setBayesianUrl(s.bayesianUrl)
    setPollingInterval(s.pollingInterval)
    setUseLocation(s.useLocation)
    setWateringMode(s.wateringMode)
    setTheme(s.theme)
  }, [])

  useEffect(() => {
    fetchServiceConfig()
      .then((data) => {
        setServicePausedState(data.config?.paused === '1')
        const mode = data.config?.watering_mode
        const plan = parseWateringPlan(data.config?.watering_plan)
        setServerPlan(plan)
        setWateringPlan(plan)
        if (mode === 'automatic' || mode === 'notification' || mode === 'custom') {
          setServerMode(mode)
          setWateringMode(mode)
        }
      })
      .catch((e) => setServiceError(e.message))
  }, [])

  const planChanged =
    wateringMode === 'custom' &&
    JSON.stringify(wateringPlan) !== JSON.stringify(serverPlan)

  const lightChanged = JSON.stringify(light) !== JSON.stringify(lightBaseline)
  const locationChanged = useLocation !== lightBaselineLocation

  // Prefill the illumination block from the server; on failure the defaults
  // stay in place and the error is shown next to the section (non-blocking:
  // the rest of the panel must remain usable offline).
  useEffect(() => {
    fetchLightingStatus()
      .then((st) => {
        const cfg = st?.config || {}
        const next = { ...LIGHT_DEFAULTS }
        for (const key of Object.keys(LIGHT_DEFAULTS)) {
          if (cfg[key] !== undefined && cfg[key] !== null) next[key] = cfg[key]
        }
        setLight(next)
        setLightBaseline(next)
        // The server owns the position too (spec §4.2): it survives a
        // browser that never opened the setup modal.
        if (cfg.useLocation === 'indoor' || cfg.useLocation === 'outdoor') {
          setUseLocation(cfg.useLocation)
          setLightBaselineLocation(cfg.useLocation)
        }
      })
      .catch((e) => setLightError(`Illuminazione non raggiungibile: ${e.message}`))
  }, [])

  const setPlantAction = (plantId, action) => {
    setWateringPlan((prev) => ({ ...prev, [plantId]: action }))
    setSaved(false)
  }

  const handleSave = async () => {
    setModeError(null)
    // Local settings first: the URLs must be applied even when the server is
    // unreachable — that is exactly the situation in which the user is
    // changing them. Everything else (mode, plan) is persisted right after,
    // now against the NEW url.
    saveSettings({ espUrl, bayesianUrl, pollingInterval, useLocation, wateringMode, theme })

    // The server is the source of truth for the watering mode: persist it so
    // the local copy can never claim a mode the backend doesn't have.
    if (wateringMode !== serverMode || planChanged) {
      try {
        await persistWateringMode(
          wateringMode,
          wateringMode === 'custom' ? wateringPlan : undefined,
        )
        setServerMode(wateringMode)
        if (wateringMode === 'custom') setServerPlan(wateringPlan)
        if (wateringMode === 'notification') {
          // User gesture: the browser only honours the permission prompt here.
          requestNotificationPermission()
        }
      } catch (e) {
        // Non-blocking: the URL switch below must still take effect. The
        // panel keeps showing the mode the server actually has.
        setModeError(
          `Impostazioni salvate, ma la modalità non è stata salvata sul server: ${e.message}`,
        )
      }
    }

    // Illuminazione (spec §4.4/§4.5): validated server-side payload, only
    // when something in the block actually changed. A server failure is
    // reported inline without blocking the local settings above.
    if (lightChanged || locationChanged) {
      setLightError(null)
      const lighting = validateLightingForm({ ...light, useLocation })
      if (!lighting.valid) {
        setLightError(
          Object.values(lighting.errors)[0] || 'Configurazione illuminazione non valida',
        )
      } else {
        try {
          await setLightingConfig(lighting.payload)
          setLightBaseline(light)
          setLightBaselineLocation(useLocation)
        } catch (e) {
          setLightError(
            `Impostazioni salvate, ma l'illuminazione non è stata salvata sul server: ${e.message}`,
          )
        }
      }
    }

    setSaved(true)
    setTimeout(() => setSaved(false), 2000)
    onSave?.()
  }

  const hasChanges = () => {
    const s = loadSettings()
    return s.espUrl !== espUrl || s.bayesianUrl !== bayesianUrl || s.pollingInterval !== pollingInterval || s.useLocation !== useLocation || s.wateringMode !== wateringMode || s.theme !== theme || planChanged || lightChanged || locationChanged
  }

  return (
    <div className="bg-white rounded-xl border border-gray-200 p-5">
      <h3 className="text-base font-semibold text-gray-700 mb-4 flex items-center gap-2">
        <span>⚙️</span> Settings
      </h3>

      <div className="space-y-4">
        <div>
          <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">ESP32 URL</label>
          <input
            type="url"
            value={espUrl}
            onChange={(e) => { setEspUrl(e.target.value); setSaved(false) }}
            placeholder="http://192.168.1.50:80"
            className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
          />
        </div>

        <div>
          <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Bayesian Server URL</label>
          <input
            type="url"
            value={bayesianUrl}
            onChange={(e) => { setBayesianUrl(e.target.value); setSaved(false) }}
            placeholder="http://localhost:8080"
            className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
          />
        </div>

<div>
          <p className="text-xs text-gray-500 uppercase tracking-wide mb-1">Polling Interval (ms)</p>
          <input
            type="number"
            value={pollingInterval}
            onChange={(e) => { setPollingInterval(parseInt(e.target.value) || 2000); setSaved(false) }}
            min={1000}
            max={30000}
            step={500}
            className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
          />
          <p className="text-xs text-gray-400 mt-1">Default: 2000ms (matches mobile app)</p>
        </div>

        {/* ── Illuminazione (spec §4.4 / §5.2) ── */}
        <div className="border-t border-gray-100 pt-4 space-y-3">
          <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">
            💡 Illuminazione
          </p>

          <div>
            <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Ambiente</label>
            <div className="flex gap-2">
              {LOCATION_OPTIONS.map((opt) => (
                <button
                  key={opt.value}
                  onClick={() => { setUseLocation(opt.value); setSaved(false) }}
                  className={`flex-1 py-2 rounded-lg text-sm font-medium ${
                    useLocation === opt.value ? 'bg-blue-500 text-white' : 'bg-gray-100 text-gray-600'
                  }`}
                >
                  {opt.icon} {opt.label}
                </button>
              ))}
            </div>
            <p className="text-xs text-amber-600 mt-1">
              All&apos;aperto l&apos;accensione automatica resta sospesa (c&apos;è già il sole);
              comandi manuali e Google Home restano attivi.
            </p>
          </div>

          <div>
            <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Profilo di crescita</label>
            <div className="flex gap-2">
              <button
                onClick={() => { setLight((p) => ({ ...p, profile_mode: 'auto' })); setSaved(false) }}
                className={`flex-1 py-2 rounded-lg text-sm font-medium ${
                  light.profile_mode === 'auto' ? 'bg-blue-500 text-white' : 'bg-gray-100 text-gray-600'
                }`}
              >
                ☀️ Auto (rotazione stagionale)
              </button>
              <button
                onClick={() => { setLight((p) => ({ ...p, profile_mode: 'manual' })); setSaved(false) }}
                className={`flex-1 py-2 rounded-lg text-sm font-medium ${
                  light.profile_mode === 'manual' ? 'bg-blue-500 text-white' : 'bg-gray-100 text-gray-600'
                }`}
              >
                🖐️ Manuale
              </button>
            </div>
            <p className="text-xs text-gray-400 mt-1">
              {light.profile_mode === 'auto'
                ? 'Il profilo segue la data: svernamento (nov–feb), crescita (mar–mag), fioritura (giu–ott)'
                : 'Profilo fisso, la rotazione stagionale resta sospesa'}
            </p>

            {light.profile_mode === 'manual' && (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 mt-2">
                {PROFILE_NAMES.map((name) => {
                  const meta = PROFILE_META[name]
                  const selected = light.profile === name
                  return (
                    <button
                      key={name}
                      onClick={() => { setLight((p) => ({ ...p, profile: name })); setSaved(false) }}
                      className={`p-2.5 rounded-lg border-2 text-left transition-all ${
                        selected
                          ? 'border-blue-500 bg-blue-50'
                          : 'border-gray-200 bg-white hover:border-gray-300'
                      }`}
                    >
                      <span className="block text-sm font-medium text-gray-700">{meta.label}</span>
                      <span className="block text-xs text-gray-400 mt-0.5">
                        {meta.intensity} · {meta.photoperiod}
                      </span>
                    </button>
                  )
                })}
              </div>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Inizio fotoperiodo</label>
              <input
                type="time"
                value={light.photoperiod_start}
                onChange={(e) => { setLight((p) => ({ ...p, photoperiod_start: e.target.value })); setSaved(false) }}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
              />
              <p className="text-xs text-gray-400 mt-1">Vuoto = mezzogiorno solare</p>
            </div>
            <div>
              <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Durata (ore)</label>
              <input
                type="number"
                min={1}
                max={24}
                step={0.5}
                value={light.photoperiod_hours}
                onChange={(e) => { setLight((p) => ({ ...p, photoperiod_hours: e.target.value })); setSaved(false) }}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
              />
            </div>
            <div>
              <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Velocità rampa up/down (min)</label>
              <input
                type="number"
                min={1}
                max={240}
                value={light.ramp_minutes}
                onChange={(e) => { setLight((p) => ({ ...p, ramp_minutes: e.target.value })); setSaved(false) }}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
              />
              <p className="text-xs text-gray-400 mt-1">Minuti per salire da 0 % al target (e riscendere)</p>
            </div>
            <div>
              <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Max driver (%)</label>
              <input
                type="number"
                min={0}
                max={100}
                value={light.driver_max_percent}
                onChange={(e) => { setLight((p) => ({ ...p, driver_max_percent: e.target.value })); setSaved(false) }}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
              />
            </div>
            <div>
              <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Derating (°C)</label>
              <input
                type="number"
                min={0}
                max={100}
                step={0.5}
                value={light.temp_derating_start_c}
                onChange={(e) => { setLight((p) => ({ ...p, temp_derating_start_c: e.target.value })); setSaved(false) }}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
              />
            </div>
            <div>
              <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Emergenza (°C)</label>
              <input
                type="number"
                min={0}
                max={100}
                step={0.5}
                value={light.temp_emergency_c}
                onChange={(e) => { setLight((p) => ({ ...p, temp_emergency_c: e.target.value })); setSaved(false) }}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
              />
            </div>
            <div className="col-span-2 sm:col-span-1">
              <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Ripresa (°C)</label>
              <input
                type="number"
                min={0}
                max={100}
                step={0.5}
                value={light.temp_resume_c}
                onChange={(e) => { setLight((p) => ({ ...p, temp_resume_c: e.target.value })); setSaved(false) }}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-400"
              />
            </div>
          </div>

          <p className="text-xs text-gray-400">
            Soglie in ordine: ripresa &lt; derating &lt; emergenza — sopra il derating l&apos;intensità
            cala fino all&apos;emergenza (spegnimento), con isteresi di ripresa.
          </p>

          {lightError && (
            <p className="text-xs text-red-500">{lightError}</p>
          )}
        </div>

        <div>
          <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Modalità innaffiatura</label>
          <div className="flex gap-2">
            {WATERING_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                onClick={() => {
                  setWateringMode(opt.value)
                  if (opt.value === 'custom') {
                    // Seed the plan from the server copy, defaulting every
                    // plant to automatic (today's behaviour).
                    setWateringPlan((prev) => {
                      if (Object.keys(prev).length) return prev
                      const next = {}
                      PLANTS.forEach((p) => { next[p.id] = serverPlan[p.id] || 'automatic' })
                      return next
                    })
                  }
                  setSaved(false)
                }}
                className={`flex-1 py-2 rounded-lg text-sm font-medium ${
                  wateringMode === opt.value ? 'bg-blue-500 text-white' : 'bg-gray-100 text-gray-600'
                }`}
              >
                {opt.icon} {opt.label}
              </button>
            ))}
          </div>
          <p className="text-xs text-gray-400 mt-1">
            {wateringMode === 'notification'
              ? 'Il server non innaffia: genera una notifica con le piante e i ml da erogare'
              : wateringMode === 'custom'
                ? 'Ogni pianta segue la scelta che le dai qui sotto'
                : 'L’innaffiatura parte automaticamente'}
          </p>

          {wateringMode === 'custom' && (
            <div className="mt-3 space-y-2">
              {PLANTS.map((plant) => {
                const action = wateringPlan[plant.id] || 'automatic'
                return (
                  <div
                    key={plant.id}
                    className="flex items-center justify-between gap-2 rounded-lg border border-gray-200 px-3 py-2"
                  >
                    <span className="text-sm text-gray-700">{plant.label}</span>
                    <div className="flex gap-1">
                      {[
                        { value: 'automatic', icon: '💧', label: 'Automatica' },
                        { value: 'notification', icon: '🔔', label: 'Notifica' },
                      ].map((opt) => (
                        <button
                          key={opt.value}
                          onClick={() => setPlantAction(plant.id, opt.value)}
                          className={`px-2.5 py-1 rounded-md text-xs font-medium ${
                            action === opt.value
                              ? opt.value === 'automatic'
                                ? 'bg-blue-500 text-white'
                                : 'bg-amber-500 text-white'
                              : 'bg-gray-100 text-gray-500 hover:bg-gray-200'
                          }`}
                        >
                          {opt.icon} {opt.label}
                        </button>
                      ))}
                    </div>
                  </div>
                )
              })}
              <p className="text-xs text-gray-400">
                💧 innaffia come in modalità automatica · 🔔 genera solo la notifica con i ml da erogare
              </p>
            </div>
          )}

          {modeError && (
            <p className="text-xs text-red-500 mt-1">{modeError}</p>
          )}
        </div>

        <div>
          <label className="block text-xs text-gray-500 uppercase tracking-wide mb-1">Tema</label>
          <div className="flex gap-2">
            {THEME_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                onClick={() => { setTheme(opt.value); setSaved(false) }}
                className={`flex-1 py-2 rounded-lg text-sm font-medium ${
                  theme === opt.value ? 'bg-blue-500 text-white' : 'bg-gray-100 text-gray-600'
                }`}
              >
                {opt.icon} {opt.label}
              </button>
            ))}
          </div>
        </div>

        <div className="border-t border-gray-100 pt-4">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-sm font-medium text-gray-700">Servizio di inferenza</p>
              <p className="text-xs text-gray-400 mt-0.5">
                {servicePaused
                  ? '⏸ In pausa — il ciclo orario è fermo (weather e azioni manuali restano attivi)'
                  : '⚪ Attivo — inferenza ogni ora (al minuto 4)'}
              </p>
              {serviceError && (
                <p className="text-xs text-red-500 mt-1">Errore: {serviceError}</p>
              )}
            </div>
            <button
              onClick={async () => {
                setServiceLoading(true)
                setServiceError(null)
                try {
                  const res = await setServicePaused(!servicePaused)
                  setServicePausedState(res.paused)
                } catch (e) {
                  setServiceError(e.message)
                } finally {
                  setServiceLoading(false)
                }
              }}
              disabled={serviceLoading}
              className={`shrink-0 px-4 py-2 rounded-lg text-sm font-semibold transition-all disabled:opacity-50 ${
                servicePaused
                  ? 'bg-green-500 hover:bg-green-600 text-white'
                  : 'bg-red-500 hover:bg-red-600 text-white'
              }`}
            >
              {serviceLoading ? '…' : servicePaused ? '▶ Riprendi' : '⏸ Metti in pausa'}
            </button>
          </div>
        </div>

        <button
          onClick={handleSave}
          disabled={!hasChanges()}
          className={`w-full py-2.5 rounded-lg font-semibold transition-all ${
            hasChanges()
              ? 'bg-blue-500 hover:bg-blue-600 text-white'
              : 'bg-gray-100 text-gray-400 cursor-not-allowed'
          }`}
        >
          {saved ? '✓ Saved!' : 'Save Settings'}
        </button>
      </div>
    </div>
  )
}