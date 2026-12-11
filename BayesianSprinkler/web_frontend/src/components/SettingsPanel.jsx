import React, { useState, useEffect } from 'react'
import { loadSettings, saveSettings } from '../services/settings.js'
import { fetchServiceConfig, setServicePaused, setWateringMode as persistWateringMode, parseWateringPlan, PLANTS } from '../services/api.js'
import { requestNotificationPermission } from '../services/browserNotifications.js'
import { LOCATION_OPTIONS, WATERING_OPTIONS, THEME_OPTIONS } from './setupOptions.js'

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

    setSaved(true)
    setTimeout(() => setSaved(false), 2000)
    onSave?.()
  }

  const hasChanges = () => {
    const s = loadSettings()
    return s.espUrl !== espUrl || s.bayesianUrl !== bayesianUrl || s.pollingInterval !== pollingInterval || s.useLocation !== useLocation || s.wateringMode !== wateringMode || s.theme !== theme || planChanged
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