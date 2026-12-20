import React, { useState, useEffect, useCallback, useRef } from 'react'
import { fetchLightingStatus, lightingOverride } from '../services/api.js'
import {
  LIGHT_MODES,
  profileLabel,
  stateLabel,
  autoSuppressedBanner,
  overrideExpired,
  overrideSecondsLeft,
} from '../services/lighting.js'

const POLL_MS = 5000
const SLIDER_DEBOUNCE_MS = 400

function formatNextSwitch(value) {
  if (!value) return null
  try {
    return new Date(value).toLocaleDateString('it-IT', { day: '2-digit', month: 'short' })
  } catch {
    return value
  }
}

function formatSeconds(total) {
  if (total == null) return ''
  const m = Math.floor(total / 60)
  const s = total % 60
  return m > 0 ? `${m} min ${s}s` : `${s}s`
}

function GaugeBar({ label, value, color }) {
  const pct = Math.max(0, Math.min(100, Number(value) || 0))
  return (
    <div>
      <div className="flex items-center justify-between text-xs text-gray-500 mb-1">
        <span>{label}</span>
        <span className="font-semibold text-gray-700">{pct.toFixed(0)} %</span>
      </div>
      <div className="h-2.5 w-full bg-gray-100 rounded-full overflow-hidden">
        <div
          className="h-full rounded-full transition-all duration-500"
          style={{ width: `${pct}%`, backgroundColor: color }}
        />
      </div>
    </div>
  )
}

export function LightingPanel({ onMessage }) {
  const [status, setStatus] = useState(null)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [percent, setPercent] = useState(80)
  const [now, setNow] = useState(() => Date.now())
  const percentRef = useRef(percent)
  const debounceRef = useRef(null)
  const percentInitialized = useRef(false)

  const load = useCallback(async () => {
    try {
      const data = await fetchLightingStatus()
      setStatus(data)
      setError(null)
      setNow(Date.now())
      // Seed the slider once from the effective target so a poll refresh
      // never yanks the handle out of the user's hand mid-drag.
      if (!percentInitialized.current) {
        percentInitialized.current = true
        const target = Number(data.targetPercent)
        if (Number.isFinite(target) && target > 0) {
          setPercent(target)
          percentRef.current = target
        }
      }
    } catch (e) {
      setError(e.message)
    }
  }, [])

  useEffect(() => {
    load()
    const id = setInterval(load, POLL_MS)
    return () => {
      clearInterval(id)
      if (debounceRef.current) clearTimeout(debounceRef.current)
    }
  }, [load])

  const mode = status?.mode || 'auto'
  const banner = autoSuppressedBanner(status)
  const override = status?.override || null
  const overrideLive = override && !overrideExpired(override, now)
  const switchAt = formatNextSwitch(status?.next_switch_at)

  const pushOverride = useCallback(async (payload, successMsg) => {
    setBusy(true)
    try {
      await lightingOverride(payload)
      if (successMsg) onMessage?.(successMsg, 'success')
      await load()
    } catch (e) {
      onMessage?.(`Errore luce: ${e.message}`, 'error')
    } finally {
      setBusy(false)
    }
  }, [load, onMessage])

  const selectMode = (value) => {
    if (busy) return
    if (value === 'auto') {
      pushOverride({ clear: true }, 'Modalità automatica ripristinata')
    } else if (value === 'manual') {
      pushOverride({ on: true, percent }, `Luce manuale al ${percent}%`)
    } else {
      pushOverride({ on: false, percent: 0 }, 'Luce spenta')
    }
  }

  // Direct relay switch (spec §5.1): one tap flips the physical relay via
  // POST /api/lighting/override, regardless of the current mode — turning
  // it on restores the last commanded level, turning it off is the same
  // as the "Spenta" mode. Outdoor and thermal protection still apply on
  // top (server side), and the firmware's 120 s anti-chattering rejects
  // any toggle issued too soon after the previous one.
  const toggleRelay = () => {
    if (busy || !status) return
    const next = !status.relay
    if (next) {
      pushOverride({ on: true, percent }, `Relè acceso — ${percent}%`)
    } else {
      pushOverride({ on: false, percent: 0 }, 'Relè spento')
    }
  }

  const onSliderChange = (value) => {
    const next = Number(value)
    setPercent(next)
    percentRef.current = next
    setNow(Date.now())
    if (debounceRef.current) clearTimeout(debounceRef.current)
    // Debounced push (spec §5.1): only while the manual mode is active.
    debounceRef.current = setTimeout(() => {
      if (mode === 'manual' && !busy) {
        pushOverride({ on: true, percent: percentRef.current }, null)
      }
    }, SLIDER_DEBOUNCE_MS)
  }

  const secondsLeft = overrideLive ? overrideSecondsLeft(override, now) : null

  return (
    <div className="bg-white rounded-xl border border-gray-200 p-5">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-base font-semibold text-gray-700 flex items-center gap-2">
          <span>💡</span> Grow Light — {status ? profileLabel(status.profile) : '…'}
        </h3>
        <div className="flex items-center gap-2">
          {status?.syncPending && (
            <span className="text-[11px] px-2 py-0.5 rounded-full bg-amber-100 text-amber-700" title="Stato salvato sul server, da risincronizzare all'ESP">
              sync pending
            </span>
          )}
          <span
            className={`text-xs font-semibold px-2.5 py-1 rounded-full ${
              status?.relay ? 'bg-green-100 text-green-700' : 'bg-gray-100 text-gray-500'
            }`}
          >
            Relè {status?.relay ? 'ON' : 'OFF'}
          </span>
          <span className="text-xs font-semibold px-2.5 py-1 rounded-full bg-blue-100 text-blue-700">
            {LIGHT_MODES.find((m) => m.value === mode)?.label || 'Automatica'}
          </span>
        </div>
      </div>

      {error && !status && (
        <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-600 mb-3">
          ⚠️ Stato luce non raggiungibile: {error}
        </div>
      )}

      {banner && (
        <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800 mb-3 flex items-start justify-between gap-3">
          <span>🌤️ {banner}</span>
          <span className="shrink-0 text-[11px] font-semibold px-2 py-0.5 rounded-full bg-amber-200 text-amber-800">
            automatica sospesa
          </span>
        </div>
      )}

      {status && (
        <div className="space-y-4">
          {/* Decision badge: the server already computes the human reason. */}
          <div className="rounded-lg bg-gray-50 border border-gray-100 px-3 py-2">
            <p className="text-sm font-medium text-gray-700">{status.decision}</p>
            <p className="text-xs text-gray-400 mt-0.5">
              {status.state === 'override' && overrideLive && secondsLeft != null && (
                <>Override {override.source} — scade tra {formatSeconds(secondsLeft)} · </>
              )}
              {status.state === 'override' && !overrideLive && override && <>Override scaduto — rientro automatico · </>}
              finestra {status.photoperiod_start}–{status.photoperiod_end}
              {status.temperature_c != null && <> · {Number(status.temperature_c).toFixed(1)} °C</>}
              {switchAt && status.profile_source === 'seasonal_rotation' && <> · prossima rotazione: {switchAt}</>}
            </p>
          </div>

          {/* Intensity gauges */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <GaugeBar label="Intensità attuale" value={status.currentPercent} color="#f59e0b" />
            <GaugeBar label="Intensità target" value={status.targetPercent} color="#2563eb" />
          </div>

          <div className="flex items-center justify-between text-xs text-gray-500">
            <span>
              Stato ciclo: <span className="font-medium text-gray-700">{stateLabel(status)}</span>
            </span>
            <span>
              Profilo: <span className="font-medium text-gray-700">{status.profile_label}</span>
              {status.profile_source === 'manual' && ' (manuale)'}
            </span>
          </div>

          {/* Direct relay switch — flips the physical relay in one tap */}
          <div className="flex items-center justify-between rounded-lg border border-gray-200 bg-white px-3 py-2.5">
            <div>
              <p className="text-sm font-medium text-gray-700">Interruttore luce</p>
              <p className="text-xs text-gray-400">
                Pilotaggio diretto del relè — bypassa fotoperiodo e profilo.
                Dopo uno spegnimento il relè resta in protezione
                anti-chattering: la riaccensione può richiedere fino a 2 min.
              </p>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={Boolean(status?.relay)}
              aria-label="Interruttore relè luce"
              onClick={toggleRelay}
              disabled={busy}
              className={`relative inline-flex h-7 w-14 shrink-0 items-center rounded-full transition-colors disabled:opacity-50 ${
                status?.relay ? 'bg-green-500' : 'bg-gray-300'
              }`}
            >
              <span
                className={`inline-block h-5 w-5 transform rounded-full bg-white shadow transition-transform ${
                  status?.relay ? 'translate-x-7' : 'translate-x-1'
                }`}
              />
            </button>
          </div>

          {/* Mode selector */}
          <div>
            <p className="text-xs text-gray-500 uppercase tracking-wide mb-2">Modalità</p>
            <div className="flex gap-2">
              {LIGHT_MODES.map((opt) => (
                <button
                  key={opt.value}
                  onClick={() => selectMode(opt.value)}
                  disabled={busy}
                  className={`flex-1 py-2 rounded-lg text-sm font-medium transition-all disabled:opacity-50 ${
                    mode === opt.value ? 'bg-blue-500 text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
                  }`}
                >
                  {opt.icon} {opt.label}
                </button>
              ))}
            </div>
          </div>

          {/* Manual dimmer (debounced toward POST /api/lighting/override) */}
          {mode === 'manual' && (
            <div>
              <div className="flex items-center justify-between text-xs text-gray-500 mb-1">
                <span>Percentuale comandata</span>
                <span className="font-semibold text-gray-700">{percent} %</span>
              </div>
              <input
                type="range"
                min={0}
                max={100}
                step={5}
                value={percent}
                disabled={busy}
                onChange={(e) => onSliderChange(e.target.value)}
                className="w-full accent-blue-600"
              />
            </div>
          )}

          {status.emergencyActive && (
            <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-600">
              🌡️ Protezione termica attiva: la luce resta spenta finché la temperatura non scende sotto la soglia di ripresa.
            </div>
          )}
        </div>
      )}

      {!status && !error && (
        <div className="flex justify-center py-6">
          <div className="w-6 h-6 border-4 border-blue-500 border-t-transparent rounded-full spinner" />
        </div>
      )}
    </div>
  )
}
