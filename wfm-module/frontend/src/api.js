import axios from 'axios'

const api = axios.create({
  baseURL: 'http://127.0.0.1:8002'
})

function toMinutes(value) {
  if (value === null || value === undefined || value === '') return null
  if (typeof value === 'string') {
    const trimmed = value.trim()
    if (!trimmed) return null
    if (trimmed.includes(':')) {
      const [hh, mm = '0'] = trimmed.split(':')
      const hour = Number(hh)
      const minute = Number(mm)
      if (!Number.isFinite(hour) || !Number.isFinite(minute)) return null
      return (hour * 60) + minute
    }
    const numeric = Number(trimmed)
    if (!Number.isFinite(numeric)) return null
    return numeric <= 24 ? numeric * 60 : numeric
  }
  const numeric = Number(value)
  if (!Number.isFinite(numeric)) return null
  return numeric <= 24 ? numeric * 60 : numeric
}

function toHHMM(value) {
  const minutes = toMinutes(value)
  if (!Number.isFinite(minutes)) return value
  const hour = Math.floor(minutes / 60)
  const minute = minutes % 60
  return `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`
}

function serializeWindowList(windows) {
  if (!Array.isArray(windows)) return windows
  return windows.map((window) => {
    if (!window || typeof window !== 'object') return window
    return {
      ...window,
      start: toHHMM(window.start),
      end: toHHMM(window.end)
    }
  })
}

function serializePlanPayload(payload) {
  if (!payload || typeof payload !== 'object') return payload
  const config = payload.config && typeof payload.config === 'object' ? payload.config : {}
  return {
    ...payload,
    config: {
      ...config,
      day_hours: Object.fromEntries(
        Object.entries(config.day_hours || {}).map(([key, value]) => [
          key,
          {
            ...value,
            start: toHHMM(value?.start),
            end: toHHMM(value?.end)
          }
        ])
      ),
      shift_options: Array.isArray(config.shift_options)
        ? config.shift_options.map((option) => ({
            ...option,
            start: toHHMM(option?.start),
            end: toHHMM(option?.end)
          }))
        : config.shift_options,
      peak_hours: Array.isArray(config.peak_hours)
        ? config.peak_hours.map((value) => toHHMM(value))
        : config.peak_hours,
      lunch_slots: Array.isArray(config.lunch_slots)
        ? config.lunch_slots.map((slot) => Array.isArray(slot) ? slot.map((value) => toHHMM(value)) : slot)
        : config.lunch_slots,
      exception_day: config.exception_day
        ? {
            ...config.exception_day,
            start: toHHMM(config.exception_day.start),
            end: toHHMM(config.exception_day.end)
          }
        : config.exception_day
    },
    demand_cells: Array.isArray(payload.demand_cells)
      ? payload.demand_cells.map((cell) => ({
          ...cell,
          hour: toHHMM(cell?.hour)
        }))
      : payload.demand_cells
  }
}

function serializeTaskPayload(payload) {
  if (!payload || typeof payload !== 'object') return payload
  return {
    ...payload,
    fixed_windows: serializeWindowList(payload.fixed_windows)
  }
}

function serializeAgentPayload(payload) {
  if (!payload || typeof payload !== 'object') return payload
  return {
    ...payload,
    max_end_hour: payload.max_end_hour === null || payload.max_end_hour === undefined
      ? payload.max_end_hour
      : toHHMM(payload.max_end_hour)
  }
}

function serializeSchedulePayload(payload) {
  if (!payload || typeof payload !== 'object') return payload
  return {
    ...payload,
    hour: toHHMM(payload.hour ?? payload.time)
  }
}

function normalizeScheduleEntry(entry) {
  if (!entry || typeof entry !== 'object') return entry
  const hourMinutes = toMinutes(entry.hour ?? entry.time)
  return {
    ...entry,
    hour: Number.isFinite(hourMinutes) ? hourMinutes : entry.hour,
    time: toHHMM(entry.time ?? entry.hour)
  }
}

function normalizePlanResponse(plan) {
  if (!plan || typeof plan !== 'object') return plan
  return {
    ...plan,
    schedule: Array.isArray(plan.schedule) ? plan.schedule.map(normalizeScheduleEntry) : plan.schedule
  }
}

function noCacheConfig() {
  return {
    headers: {
      'Cache-Control': 'no-cache, no-store, must-revalidate',
      Pragma: 'no-cache'
    },
    params: {
      _ts: Date.now()
    }
  }
}

export async function getTasks() {
  const { data } = await api.get('/tasks', noCacheConfig())
  return data
}

export async function getAgents() {
  const { data } = await api.get('/agents', noCacheConfig())
  return data
}

export async function addTask(payload) {
  const { data } = await api.post('/tasks', serializeTaskPayload(payload))
  return data
}

export async function updateTask(taskId, payload) {
  const { data } = await api.patch(`/tasks/${taskId}`, payload)
  return data
}

export async function deleteTask(taskId) {
  const { data } = await api.delete(`/tasks/${taskId}`)
  return data
}

export async function addAgent(payload) {
  const { data } = await api.post('/agents', serializeAgentPayload(payload))
  return data
}

export async function updateAgent(agentId, payload) {
  const { data } = await api.patch(`/agents/${agentId}`, payload)
  return data
}

export async function deleteAgent(agentId) {
  const { data } = await api.delete(`/agents/${agentId}`)
  return data
}

export async function generatePlan(payload) {
  const { data } = await api.post('/plans/generate', serializePlanPayload(payload), { timeout: 310000 })
  return normalizePlanResponse(data)
}

export async function getPlan(planId) {
  const { data } = await api.get(`/plans/${planId}`, noCacheConfig())
  return normalizePlanResponse(data)
}

export async function updateScheduleEntry(planId, entryId, payload) {
  const { data } = await api.patch(`/plans/${planId}/entries/${entryId}`, serializeSchedulePayload(payload))
  return normalizeScheduleEntry(data)
}

export async function deleteScheduleEntry(planId, entryId) {
  const { data } = await api.delete(`/plans/${planId}/entries/${entryId}`)
  return data
}

export async function createScheduleEntry(planId, payload) {
  const { data } = await api.post(`/plans/${planId}/entries`, serializeSchedulePayload(payload))
  return normalizeScheduleEntry(data)
}

export async function bulkReplaceScheduleEntries(planId, entries) {
  const { data } = await api.post(
    `/plans/${planId}/entries/bulk-replace`,
    { entries: Array.isArray(entries) ? entries.map(serializeSchedulePayload) : [] },
    { timeout: 310000 }
  )
  return data
}

export async function postprocessDailyPlan(planId) {
  const { data } = await api.post(`/plans/${planId}/postprocess-daily`)
  return normalizePlanResponse(data)
}

export async function declareAbsence(planId, payload) {
  const { data } = await api.post(`/plans/${planId}/absences`, payload)
  return data
}

export async function swapScheduleEntries(planId, payload) {
  const { data } = await api.post(`/plans/${planId}/swap`, payload)
  return data
}

export async function importWorkbook(file) {
  const form = new FormData()
  form.append('file', file)
  const { data } = await api.post('/imports/workbook', form, {
    headers: { 'Content-Type': 'multipart/form-data' }
  })
  return data
}

export function exportPlanUrl(planId) {
  return `${api.defaults.baseURL}/plans/${planId}/export`
}

export async function getHistory() {
  const { data } = await api.get('/plans/history', noCacheConfig())
  return data
}
