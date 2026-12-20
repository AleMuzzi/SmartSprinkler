import { loadSettings } from './settings.js'

const TIMEOUT = 5000

async function fetchWithTimeout(url, options = {}) {
  const controller = new AbortController()
  const id = setTimeout(() => controller.abort(), TIMEOUT)
  try {
    const res = await fetch(url, { ...options, signal: controller.signal })
    clearTimeout(id)
    return res
  } catch (e) {
    clearTimeout(id)
    throw e
  }
}

export function getSettings() {
  return loadSettings()
}

export async function fetchCistern(baseUrl) {
  const url = baseUrl || getSettings().bayesianUrl
  const res = await fetchWithTimeout(`${url}/api/cistern`)
  if (!res.ok) throw new Error(`cistern fetch failed: ${res.status}`)
  return res.json()
}

export async function refillCistern(baseUrl) {
  const url = baseUrl || getSettings().bayesianUrl
  const res = await fetchWithTimeout(`${url}/api/cistern/refill`, {
    method: 'POST',
  })
  if (!res.ok) throw new Error(`cistern refill failed: ${res.status}`)
  return res.json()
}

export async function fetchEspStatus() {
  const { espUrl } = getSettings()
  const res = await fetchWithTimeout(`${espUrl}/status`)
  if (!res.ok) throw new Error(`ESP status failed: ${res.status}`)
  return res.json()
}

export async function fetchEspHealth() {
  const { espUrl } = getSettings()
  const res = await fetchWithTimeout(`${espUrl}/health`)
  if (!res.ok) throw new Error(`ESP health failed: ${res.status}`)
  return res.json()
}

export async function fetchFirmwareVersion() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/esp/version`)
  if (!res.ok) throw new Error(`Firmware version fetch failed: ${res.status}`)
  const data = await res.json()
  return data.version || '-'
}

export function uploadFirmware(file, onProgress) {
  const { bayesianUrl } = getSettings()
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    const form = new FormData()
    form.append('file', file)

    xhr.open('POST', `${bayesianUrl}/api/esp/ota`)
    xhr.upload.addEventListener('progress', (evt) => {
      if (evt.lengthComputable && onProgress) {
        onProgress(Math.round((evt.loaded / evt.total) * 100))
      }
    })
    xhr.addEventListener('load', () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        onProgress?.(100)
        resolve(JSON.parse(xhr.responseText || '{"status":"ok"}'))
      } else {
        let msg = `Upload failed: ${xhr.status}`
        try {
          const body = JSON.parse(xhr.responseText)
          if (body.detail) msg = body.detail
        } catch (e) { /* keep default */ }
        reject(new Error(msg))
      }
    })
    xhr.addEventListener('error', () => reject(new Error('Network error during upload')))
    xhr.send(form)
  })
}

export async function sendEspCommand(action, target, extra = {}) {
  const { espUrl } = getSettings()
  const body = { action, target }
  if (extra.amount !== undefined) body.amount = extra.amount
  if (extra.force) body.force = true
  const res = await fetchWithTimeout(`${espUrl}/command`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`ESP command failed: ${res.status}`)
  return res.json()
}

export async function fetchBayesianHealth() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/health`)
  if (!res.ok) throw new Error(`Bayesian health failed: ${res.status}`)
  return res.json()
}

export async function fetchBayesianPlantStatus() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/plants/status`)
  if (!res.ok) throw new Error(`Bayesian plant status failed: ${res.status}`)
  return res.json()
}

export async function fetchBayesianWeatherStatus() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/weather/status`)
  if (!res.ok) throw new Error(`Bayesian weather status failed: ${res.status}`)
  return res.json()
}

export async function fetchDashboard() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/dashboard`)
  if (!res.ok) throw new Error(`Dashboard failed: ${res.status}`)
  return res.json()
}

export async function fetchAuditLog({ filter = '', category = null, limit = 200, startDate = null, endDate = null } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  if (filter) params.set('filter', filter)
  if (category) params.set('category', category)
  if (limit) params.set('limit', String(limit))
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)
  const qs = params.toString()
  const url = `${bayesianUrl}/api/audit-log${qs ? '?' + qs : ''}`
  const res = await fetchWithTimeout(url)
  if (!res.ok) throw new Error(`Audit log failed: ${res.status}`)
  return res.json()
}

export async function deleteAuditLog({ startDate = null, endDate = null } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)
  const qs = params.toString()
  const url = `${bayesianUrl}/api/audit-log${qs ? '?' + qs : ''}`
  const res = await fetchWithTimeout(url, { method: 'DELETE' })
  if (!res.ok) throw new Error(`Audit log delete failed: ${res.status}`)
  return res.json()
}

// ── Combined server + ESP log endpoint ────────────────────────────────
// Each entry carries a ``source`` field ('server' | 'esp') so the UI can
// badge or filter per origin.

export async function fetchLogs({ source = 'all', filter = '', category = null, levelMin = 'info', limit = 200, startDate = null, endDate = null } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  params.set('source', source)
  if (filter) params.set('filter', filter)
  if (category) params.set('category', category)
  // ``levelMin`` is always sent so the default on the UI and the default on
  // the server stay in sync; pass an explicit value to override.
  params.set('level_min', levelMin)
  if (limit) params.set('limit', String(limit))
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)
  const qs = params.toString()
  const url = `${bayesianUrl}/api/logs${qs ? '?' + qs : ''}`
  const res = await fetchWithTimeout(url)
  if (!res.ok) throw new Error(`Logs fetch failed: ${res.status}`)
  return res.json()
}

export async function deleteLogs({ source = 'all', startDate = null, endDate = null } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  params.set('source', source)
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)
  const qs = params.toString()
  const url = `${bayesianUrl}/api/logs${qs ? '?' + qs : ''}`
  const res = await fetchWithTimeout(url, { method: 'DELETE' })
  if (!res.ok) throw new Error(`Logs delete failed: ${res.status}`)
  return res.json()
}

export async function exportLogsCsv({ source = 'all', filter = '', category = null, levelMin = 'info' } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  params.set('source', source)
  if (filter) params.set('filter', filter)
  if (category) params.set('category', category)
  params.set('level_min', levelMin)
  const qs = params.toString()
  const url = `${bayesianUrl}/api/logs/export${qs ? '?' + qs : ''}`
  const res = await fetchWithTimeout(url)
  if (!res.ok) throw new Error(`Logs export failed: ${res.status}`)
  return { blob: await res.blob(), contentDisposition: res.headers.get('content-disposition') || '' }
}

export async function exportAuditLogCsv({ filter = '', category = null, startDate = null, endDate = null } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  if (filter) params.set('filter', filter)
  if (category) params.set('category', category)
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)
  const qs = params.toString()
  const url = `${bayesianUrl}/api/audit-log/export${qs ? '?' + qs : ''}`
  const res = await fetchWithTimeout(url)
  if (!res.ok) throw new Error(`Audit log export failed: ${res.status}`)
  return { blob: await res.blob(), contentDisposition: res.headers.get('content-disposition') || '' }
}

export async function sendBayesianManualWater(plantType) {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/plants/manual-water`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ plant_type: plantType }),
  })
  if (!res.ok) throw new Error(`Bayesian manual water failed: ${res.status}`)
  return res.json()
}

export async function runInference() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/inference/run`, {
    method: 'POST',
  })
  if (!res.ok) throw new Error(`Inference run failed: ${res.status}`)
  return res.json()
}

export async function fetchServiceConfig() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/service/config`)
  if (!res.ok) throw new Error(`Service config fetch failed: ${res.status}`)
  return res.json()
}

export async function setServicePaused(paused) {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(
    `${bayesianUrl}/api/service/${paused ? 'pause' : 'resume'}`,
    { method: 'POST' },
  )
  if (!res.ok) throw new Error(`Service ${paused ? 'pause' : 'resume'} failed: ${res.status}`)
  return res.json()
}

export async function fetchWateringMode() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/service/config`)
  if (!res.ok) throw new Error(`Watering mode fetch failed: ${res.status}`)
  const data = await res.json()
  const mode = data.config?.watering_mode
  return mode === 'notification' || mode === 'custom' ? mode : 'automatic'
}

// The per-plant plan is persisted as a JSON blob in service_config.
export function parseWateringPlan(raw) {
  if (!raw) return {}
  try {
    const plan = JSON.parse(raw)
    return plan && typeof plan === 'object' ? plan : {}
  } catch {
    return {}
  }
}

export async function setWateringMode(mode, plan) {
  const { bayesianUrl } = getSettings()
  const body = mode === 'custom' && plan ? { mode, plan } : { mode }
  const res = await fetchWithTimeout(`${bayesianUrl}/api/service/watering-mode`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`Watering mode save failed: ${res.status}`)
  return res.json()
}

// ── Watering notifications (bell / mobile app) ────────────────────────
// The server owns the history and the unread badge so the portal and the
// app always agree on what has already been seen.

export async function fetchNotifications(limit = 50) {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/notifications?limit=${limit}`)
  if (!res.ok) throw new Error(`Notifications fetch failed: ${res.status}`)
  return res.json()
}

export async function openNotification(id) {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/notifications/${id}/open`, { method: 'POST' })
  if (!res.ok) throw new Error(`Notification open failed: ${res.status}`)
  return res.json()
}

export async function readNotification(id) {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/notifications/${id}/read`, { method: 'POST' })
  if (!res.ok) throw new Error(`Notification read failed: ${res.status}`)
  return res.json()
}

export async function readAllNotifications() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/notifications/read-all`, { method: 'POST' })
  if (!res.ok) throw new Error(`Notifications read-all failed: ${res.status}`)
  return res.json()
}

export async function fetchCharts({ startDate = null, endDate = null, bucket = '1h' } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)
  params.set('bucket', bucket)
  const qs = params.toString()
  const url = `${bayesianUrl}/api/charts${qs ? '?' + qs : ''}`
  const res = await fetchWithTimeout(url)
  if (!res.ok) throw new Error(`Charts fetch failed: ${res.status}`)
  return res.json()
}

// ── Grow light (docs/smart_lighting_implementation.md §4.5) ────────────
// Always through the centralised client (base URL from settings), never a
// raw fetch, so the resolved-URL fix stays in one place.

export async function fetchLightingStatus() {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/lighting/status`)
  if (!res.ok) throw new Error(`Lighting status fetch failed: ${res.status}`)
  return res.json()
}

// Partial config update: only the fields present in ``patch`` are merged
// server-side, so the settings panel can save the illumination block alone.
export async function setLightingConfig(patch) {
  const { bayesianUrl } = getSettings()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/lighting/config`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  })
  if (!res.ok) {
    let msg = `Lighting config save failed: ${res.status}`
    try {
      const body = await res.json()
      if (body?.detail) msg = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
    } catch { /* keep the status-based message */ }
    throw new Error(msg)
  }
  return res.json()
}

// Manual override from the panel: {clear:true} returns to automatic, any
// other call needs ``on`` plus the brightness the slider commands.
export async function lightingOverride({ clear = false, on = null, percent = null, expiresAt = null } = {}) {
  const { bayesianUrl } = getSettings()
  const body = { clear }
  if (!clear) {
    body.on = on
    if (percent !== null && percent !== undefined) body.percent = percent
    if (expiresAt) body.expiresAt = expiresAt
  }
  const res = await fetchWithTimeout(`${bayesianUrl}/api/lighting/override`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw new Error(`Lighting override failed: ${res.status}`)
  return res.json()
}

export async function fetchLightingHistory({ startDate = null, endDate = null, limit = 2000 } = {}) {
  const { bayesianUrl } = getSettings()
  const params = new URLSearchParams()
  if (startDate) params.set('start_date', startDate)
  if (endDate) params.set('end_date', endDate)
  if (limit) params.set('limit', String(limit))
  const qs = params.toString()
  const res = await fetchWithTimeout(`${bayesianUrl}/api/lighting/history${qs ? '?' + qs : ''}`)
  if (!res.ok) throw new Error(`Lighting history fetch failed: ${res.status}`)
  return res.json()
}

export const PLANTS = [
  { id: 'habanero', label: 'Habanero' },
  { id: 'naga_morich', label: 'Naga Morich' },
  { id: 'carolina_reaper', label: 'Carolina Reaper' },
  { id: 'rosmarino', label: 'Rosmarino' },
]