import React, { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import * as XLSX from 'xlsx'
import jsPDF from 'jspdf'
import autoTable from 'jspdf-autotable'
import {
  addAgent,
  addTask,
  declareAbsence,
  deleteAgent,
  deleteTask,
  exportPlanUrl,
  generatePlan,
  getPlan,
  getAgents,
  getHistory,
  getTasks,
  importWorkbook,
  postprocessDailyPlan,
  swapScheduleEntries,
  bulkReplaceScheduleEntries,
  createScheduleEntry,
  deleteScheduleEntry,
  updateAgent,
  updateTask,
  updateScheduleEntry
} from './api'

const dayNames = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
const fullDayNames = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
const bloc6DayIndexes = dayNames.map((_, idx) => idx).filter((idx) => idx !== 6)
const monthOptions = [
  { value: 1, label: 'Janvier' },
  { value: 2, label: 'Fevrier' },
  { value: 3, label: 'Mars' },
  { value: 4, label: 'Avril' },
  { value: 5, label: 'Mai' },
  { value: 6, label: 'Juin' },
  { value: 7, label: 'Juillet' },
  { value: 8, label: 'Aout' },
  { value: 9, label: 'Septembre' },
  { value: 10, label: 'Octobre' },
  { value: 11, label: 'Novembre' },
  { value: 12, label: 'Decembre' }
]

const defaultDayHours = {
  0: { start: 8, end: 20 },
  1: { start: 8, end: 20 },
  2: { start: 8, end: 20 },
  3: { start: 8, end: 20 },
  4: { start: 8, end: 20 },
  5: { start: 8, end: 20 },
  6: { start: 8, end: 13 }
}

const shiftOptionsRandom = [
  { start: 8, end: 12 },
  { start: 9, end: 15 },
  { start: 12, end: 18 },
  { start: 14, end: 20 }
]

const vividTaskPalette = [
  '#ff006e',
  '#ff5400',
  '#ffbe0b',
  '#00b894',
  '#00bbf9',
  '#3a86ff',
  '#8338ec',
  '#ef476f',
  '#06d6a0',
  '#118ab2'
]

function colorFromTaskName(name) {
  if (!name) return '#93c5fd'
  if (String(name).toUpperCase() === 'PAUSE') return '#facc15'
  const normalizedName = normalizeTaskName(name)
  if (normalizedName.includes('recherche')) return '#f97316'
  if (normalizedName.includes('reception')) return '#2563eb'
  let hash = 0
  const s = displayTaskName(name)
  for (let i = 0; i < s.length; i += 1) {
    hash = ((hash << 5) - hash) + s.charCodeAt(i)
    hash |= 0
  }
  const idx = Math.abs(hash) % vividTaskPalette.length
  return vividTaskPalette[idx]
}

function randomColor() {
  return vividTaskPalette[Math.floor(Math.random() * vividTaskPalette.length)]
}

function hourRange(startHour, endHour) {
  const out = []
  const start = Number(startHour)
  const end = Number(endHour)
  for (let h = start; h < end; h += 1) out.push(h)
  return out
}

function toHourLabel(h) {
  const raw = Number(h) || 0
  const mins = raw <= 24 ? raw * 60 : raw
  const hh = Math.floor(mins / 60)
  const mm = mins % 60
  return `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}`
}

function normalizeHourBucket(hourValue) {
  const raw = Number(hourValue)
  if (!Number.isFinite(raw)) return null
  if (raw <= 24) return raw
  return Math.floor(raw / 60)
}

function toScheduleHourValue(targetHourBucket, templateHourValue) {
  const bucket = Number(targetHourBucket)
  const template = Number(templateHourValue)
  if (!Number.isFinite(bucket)) return templateHourValue
  if (Number.isFinite(template) && template > 24) return bucket * 60
  return bucket
}

function parseHourSpreadsheetValue(value) {
  if (typeof value === 'number') {
    if (value > 0 && value < 1) {
      const totalMinutes = Math.round(value * 24 * 60)
      return Math.floor(totalMinutes / 60)
    }
    if (value <= 24) return Math.floor(value)
    return Math.floor(value / 60)
  }

  const raw = String(value || '').trim()
  if (!raw) return null

  if (raw.includes(':')) {
    const [hh] = raw.split(':')
    const hour = Number(hh)
    return Number.isFinite(hour) ? hour : null
  }

  const numeric = Number(raw.replace(',', '.'))
  if (!Number.isFinite(numeric)) return null
  if (numeric > 0 && numeric < 1) {
    const totalMinutes = Math.round(numeric * 24 * 60)
    return Math.floor(totalMinutes / 60)
  }
  if (numeric <= 24) return Math.floor(numeric)
  return Math.floor(numeric / 60)
}

function parsePercentageSpreadsheetValue(value) {
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return null
    // Excel percentages are often exported as 0.25 for 25%.
    const asPercent = value > 0 && value <= 1 ? value * 100 : value
    return Math.max(0, Math.round(asPercent))
  }

  const raw = String(value || '').trim()
  if (!raw) return null

  const normalized = raw.replace('%', '').replace(',', '.')
  const numeric = Number(normalized)
  if (!Number.isFinite(numeric)) return null
  return Math.max(0, Math.round(numeric))
}

function formatHoursToHHMM(totalHours) {
  const mins = Math.round((Number(totalHours) || 0) * 60)
  const h = Math.floor(mins / 60)
  const m = mins % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

function formatClickTime(timestampMs) {
  if (!timestampMs) return '--'
  return new Date(timestampMs).toLocaleTimeString('fr-FR', { hour12: false })
}

function formatDurationMs(durationMs) {
  if (durationMs === null || durationMs === undefined || durationMs === '') return '--'
  const value = Number(durationMs)
  if (!Number.isFinite(value) || value < 0) return '--'
  return `${(value / 1000).toFixed(2)}s`
}

const MONTHLY_GENERATION_UI_TIMEOUT_MS = 140000
const MONTHLY_GENERATION_UI_TIMEOUT_LABEL = '140 secondes'
const DAILY_GENERATION_UI_TIMEOUT_MS = 900000
const DAILY_GENERATION_UI_TIMEOUT_LABEL = '15 minutes'
const DAILY_GENERATION_BEST_EFFORT_MS = 120000
const DAILY_GENERATION_BEST_EFFORT_LABEL = '2 minutes'
const GENERATION_BACKEND_MARGIN_MS = 10000
const DAILY_GENERATION_MAX_ATTEMPTS = 120

function computeBackendGenerationTimeoutSeconds() {
  const safeWindowMs = Math.max(20000, MONTHLY_GENERATION_UI_TIMEOUT_MS - GENERATION_BACKEND_MARGIN_MS)
  return Math.min(140, Math.max(20, Math.floor(safeWindowMs / 1000)))
}

function getGenerationUiTimeoutMs(scope) {
  return scope === 'daily' ? DAILY_GENERATION_UI_TIMEOUT_MS : MONTHLY_GENERATION_UI_TIMEOUT_MS
}

function getGenerationUiTimeoutLabel(scope) {
  return scope === 'daily' ? DAILY_GENERATION_UI_TIMEOUT_LABEL : MONTHLY_GENERATION_UI_TIMEOUT_LABEL
}

function formatGenerationDetail(detail) {
  const raw = String(detail || '').trim()
  if (!raw) return ''

  const c2CapacityMatch = raw.match(
    /(\d{4}-\d{2}-\d{2}): C2 impossible \(cible (\d+)h > capacite (\d+)h, minimum acceptable (\d+)h, marge 10% = (\d+)h(?: avec contraintes actives)?(.*)\)$/
  )
  if (c2CapacityMatch) {
    const [, day, target, capacity, minimum, margin, extraDetail] = c2CapacityMatch
    const cleanedExtra = String(extraDetail || '')
      .replace(/^\s*[;,]\s*/, '')
      .trim()
    return [
      `${day} | C2 Bloc 5: cible ${target}h, capacite ${capacity}h, minimum acceptable ${minimum}h, marge 10% = ${margin}h.`,
      cleanedExtra ? `Contexte: ${cleanedExtra}.` : ''
    ].filter(Boolean).join(' ')
  }

  const c2ActualMatch = raw.match(
    /(\d{4}-\d{2}-\d{2}): C2 impossible \(cible (\d+)h, realise (\d+)h, marge (\d+)h\)/
  )
  if (c2ActualMatch) {
    const [, day, target, actual, margin] = c2ActualMatch
    const minimum = Math.max(0, Number(target) - Number(margin))
    return `${day} | C2 Bloc 5: cible ${target}h, realise ${actual}h, minimum acceptable ${minimum}h, marge 10% = ${margin}h.`
  }

  return raw
}

function shouldHideGenerationLogLine(line) {
  const text = String(line || '').trim()
  if (!text) return true
  if (/^Semaine\s+\d+\s*\|/i.test(text)) return true
  if (/supplementaire\(s\)\s+masquee\(s\)|supplementaire\(s\)\s+masquees/i.test(text)) return true
  if (/^Generation reussie apres\s+\d+\s+tentative\(s\)/i.test(text)) return true
  if (/\(C[2-9]\)\s*$/i.test(text)) return true
  return false
}

function hourToTimeValue(hour) {
  return `${String(Number(hour) || 0).padStart(2, '0')}:00`
}

function timeValueToHour(value) {
  if (!value || !value.includes(':')) return 0
  return Number(value.split(':')[0])
}

function fixMojibake(value) {
  const input = String(value || '')
  try {
    return decodeURIComponent(escape(input))
  } catch (_) {
    return input
  }
}

function buildMatrixCellDisplay(cellSlots) {
  const slots = Array.isArray(cellSlots) ? cellSlots : []
  const workSlots = slots.filter((slot) => slot?.slot_type === 'work')
  const breakSlots = slots.filter((slot) => slot?.slot_type === 'break')
  const uniqueWorkTaskNames = [...new Set(workSlots.map((slot) => slot?.task_name).filter(Boolean))]
  const hasWork = workSlots.length > 0
  const hasBreak = breakSlots.length > 0
  const hasConflict = uniqueWorkTaskNames.length > 1 || workSlots.length > 1

  if (hasConflict) {
    return {
      label: uniqueWorkTaskNames.map((name) => displayTaskName(name)).join(' / ') || 'Conflit',
      background: '#fecaca',
      hasBreak,
      hasWork,
      hasConflict: true
    }
  }

  if (hasWork) {
    const primaryTaskName = uniqueWorkTaskNames[0] || workSlots[0]?.task_name || ''
    return {
      label: uniqueWorkTaskNames.map((name) => displayTaskName(name)).join(' / '),
      background: primaryTaskName ? colorFromTaskName(primaryTaskName) : '#bfdbfe',
      hasBreak,
      hasWork,
      hasConflict: false
    }
  }

  if (hasBreak) {
    return {
      label: 'Pause',
      background: '#facc15',
      hasBreak: true,
      hasWork: false,
      hasConflict: false
    }
  }

  return {
    label: '',
    background: '#bfdbfe',
    hasBreak: false,
    hasWork: false,
    hasConflict: false
  }
}

function displayTaskName(value) {
  const decoded = fixMojibake(value)
  if (String(decoded || '').trim().toUpperCase() === 'RATTRAPAGE') return 'Renfort'
  return decoded
}

const reinforcementDisplayNames = {
  'RENFORT AUTO 1': 'Renfort 1 chaima',
  'RENFORT AUTO 2': 'Renfort 2 yesser',
  'RENFORT AUTO 3': 'Renfort 3',
  'RENFORT AUTO 4': 'Renfort 4'
}

const reinforcementCanonicalNames = Object.fromEntries(
  Object.entries(reinforcementDisplayNames).map(([rawName, label]) => [label, rawName])
)

function getReinforcementIndex(name) {
  const raw = String(name || '').trim()
  if (!raw) return null

  const autoMatch = raw.match(/^RENFORT AUTO\s*(\d+)$/i)
  if (autoMatch) return Number(autoMatch[1])

  const namedMatch = raw.match(/^RENFORT\s*(\d+)(?:\s|$)/i)
  if (namedMatch) return Number(namedMatch[1])

  return null
}

function isReinforcementAgentName(name) {
  return getReinforcementIndex(name) !== null
}

function canonicalPlanningAgentName(name) {
  const raw = String(name || '').trim()
  if (reinforcementCanonicalNames[raw]) return reinforcementCanonicalNames[raw]

  const index = getReinforcementIndex(raw)
  if (index && index >= 1 && index <= 4) {
    return `RENFORT AUTO ${index}`
  }

  return raw
}

function displayAgentName(name) {
  const raw = canonicalPlanningAgentName(name)
  return reinforcementDisplayNames[raw] || raw
}

function getPlanningColumnAgentNames(agentNames) {
  const seenLabels = new Set()
  const regularAgents = []
  const reinforcementAgents = []

  ;(agentNames || []).forEach((agentName) => {
    const canonicalName = canonicalPlanningAgentName(agentName)
    const label = displayAgentName(canonicalName)
    if (!label || seenLabels.has(label)) return
    seenLabels.add(label)
    if (isReinforcementAgentName(canonicalName)) reinforcementAgents.push(canonicalName)
    else regularAgents.push(canonicalName)
  })

  return [...regularAgents, ...reinforcementAgents]
}

function buildCanonicalPerAgentMap(sourcePerAgent) {
  const out = {}
  Object.entries(sourcePerAgent || {}).forEach(([agentName, hours]) => {
    const canonicalName = canonicalPlanningAgentName(agentName)
    if (!canonicalName) return
    const current = Number(out[canonicalName] || 0)
    const next = Number(hours) || 0
    if (isReinforcementAgentName(canonicalName)) {
      // Old plans may contain both alias and AUTO key for same renfort; avoid visual double-counting.
      out[canonicalName] = Math.min(10, Math.max(current, next))
    } else {
      out[canonicalName] = current + next
    }
  })
  return out
}

function buildWeeklyTotalsAfterSundays(rows, orderedAgentNames) {
  const result = {}
  const makeEmptyTotals = () => Object.fromEntries((orderedAgentNames || []).map((name) => [name, 0]))
  let runningTotals = makeEmptyTotals()

  ;(rows || []).forEach((row) => {
    ;(orderedAgentNames || []).forEach((agentName) => {
      runningTotals[agentName] = Number(runningTotals[agentName] || 0) + (Number(row?.perAgent?.[agentName] || 0) || 0)
    })
    const dateStr = String(row?.date || '')
    const dateObj = new Date(`${dateStr}T00:00:00`)
    const isSunday = !Number.isNaN(dateObj.getTime()) && dateObj.getDay() === 0
    if (!isSunday) return

    result[dateStr] = { ...runningTotals }
    runningTotals = makeEmptyTotals()
  })

  return result
}

function normalizeTaskName(value) {
  return displayTaskName(value)
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .trim()
}

function sortTasksByOrder(tasks) {
  const desiredOrder = ['reception', 'recherche', 'astreinte', 'retard', 'reservee', 'chat']
  const sortedTasks = []
  const remaining = [...tasks]

  for (const desired of desiredOrder) {
    const idx = remaining.findIndex((t) => normalizeTaskName(t.name).includes(desired))
    if (idx >= 0) {
      sortedTasks.push(remaining[idx])
      remaining.splice(idx, 1)
    }
  }

  return [...sortedTasks, ...remaining]
}

function fixedWindowRequired(task, hour) {
  const windows = Array.isArray(task?.fixed_windows) ? task.fixed_windows : []
  let required = 0
  windows.forEach((w) => {
    if (!w) return
    const startRaw = w.start
    const endRaw = w.end
    const agentsRaw = Number(w.agents || 0)
    if (startRaw === undefined || endRaw === undefined || !Number.isFinite(agentsRaw)) return
    const startHour = typeof startRaw === 'string' && startRaw.includes(':') ? Number(startRaw.split(':')[0]) : Number(startRaw)
    const endHour = typeof endRaw === 'string' && endRaw.includes(':') ? Number(endRaw.split(':')[0]) : Number(endRaw)
    if (!Number.isFinite(startHour) || !Number.isFinite(endHour) || endHour <= startHour) return
    if (hour >= startHour && hour < endHour) required = Math.max(required, agentsRaw)
  })
  return Math.max(0, Math.round(required))
}

function astreinteCarryToReception(tasks, hour) {
  let carry = 0
  tasks.forEach((task) => {
    if (!normalizeTaskName(task?.name).includes('astreinte')) return
    const windows = Array.isArray(task?.fixed_windows) ? task.fixed_windows : []
    windows.forEach((w) => {
      if (!w) return
      const endRaw = w.end
      const agentsRaw = Number(w.agents || 0)
      const endHour = typeof endRaw === 'string' && String(endRaw).includes(':') ? Number(String(endRaw).split(':')[0]) : Number(endRaw)
      if (!Number.isFinite(endHour) || !Number.isFinite(agentsRaw) || agentsRaw <= 0) return
      if (hour >= endHour) carry += Math.round(agentsRaw)
    })
  })
  return Math.max(0, carry)
}

function getSlotTimeLabel(slot) {
  if (slot?.time) return slot.time
  const raw = Number(slot?.hour || 0)
  if (raw > 24) {
    const h = Math.floor(raw / 60)
    const m = raw % 60
    return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
  }
  return toHourLabel(raw)
}

export default function App() {
  const savedHourModelStorageKey = 'wfm_saved_hour_model'
  const demandMapStorageKey = 'wfm_demand_map'
  const minAgentsMapStorageKey = 'wfm_min_agents_map'
  const globalHourPercentMapStorageKey = 'wfm_global_hour_percent_map'
  const absenceRateStorageKey = 'wfm_absence_rate'
  const chatLineCotStorageKey = 'wfm_chat_line_cot'
  const bloc6SelectedDateStorageKey = 'wfm_bloc6_selected_date'
  const bloc6ActiveDayStorageKey = 'wfm_bloc6_active_day'
  const generationLogsStorageKey = 'wfm_generation_logs'
  const lastPlanIdStorageKey = 'wfm_last_plan_id'
  const lastPlannerSnapshotStorageKey = 'wfm_last_planner_snapshot'
  const [tasks, setTasks] = useState([])
  const generationLogLimit = 10
  const [agents, setAgents] = useState([])
  const [taskName, setTaskName] = useState('')
  const [editingTaskId, setEditingTaskId] = useState(null)
  const [editingTaskName, setEditingTaskName] = useState('')
  const [agentName, setAgentName] = useState('')
  const [selectedTaskIds, setSelectedTaskIds] = useState([])

  const [year, setYear] = useState(new Date().getFullYear())
  const [month, setMonth] = useState(new Date().getMonth() + 1)
  const [offDaysPerWeek, setOffDaysPerWeek] = useState(2)
  const [maxLunchBreaks, setMaxLunchBreaks] = useState(3)
  const [weekStart, setWeekStart] = useState('Monday')
  const [dayHours, setDayHours] = useState(defaultDayHours)
  const [exceptionDayOfWeek, setExceptionDayOfWeek] = useState(6)
  const [exceptionAgentCount, setExceptionAgentCount] = useState(3)
  const [exceptionStart, setExceptionStart] = useState('08:00')
  const [exceptionEnd, setExceptionEnd] = useState('13:00')
  const [monthlyHoursInput, setMonthlyHoursInput] = useState(Array.from({ length: 31 }, () => ''))
  const [absenceRate, setAbsenceRate] = useState(() => {
    try {
      const raw = window.localStorage.getItem(absenceRateStorageKey)
      return raw !== null ? String(raw) : '0'
    } catch (_) {
      return '0'
    }
  })
  const [chatLineCot, setChatLineCot] = useState(() => {
    try {
      const raw = window.localStorage.getItem(chatLineCotStorageKey)
      return raw !== null ? String(raw) : '0'
    } catch (_) {
      return '0'
    }
  })
  const [monthlyInteractionsInput, setMonthlyInteractionsInput] = useState(Array.from({ length: 31 }, () => ''))
  const [activeDemandDay, setActiveDemandDay] = useState(() => {
    try {
      const raw = Number(window.localStorage.getItem(bloc6ActiveDayStorageKey))
      return Number.isFinite(raw) && raw >= 0 && raw <= 6 ? raw : 0
    } catch (_) {
      return 0
    }
  })
  const [hourModelTargetDays, setHourModelTargetDays] = useState(
    () => Object.fromEntries(bloc6DayIndexes.map((idx) => [idx, true]))
  )
  const [hourModelTargetHours, setHourModelTargetHours] = useState({})
  const [demandMap, setDemandMap] = useState(() => {
    try {
      const raw = window.localStorage.getItem('wfm_demand_map')
      return raw ? JSON.parse(raw) : {}
    } catch (_) { return {} }
  })
  const [minAgentsMap, setMinAgentsMap] = useState(() => {
    try {
      const raw = window.localStorage.getItem(minAgentsMapStorageKey)
      return raw ? JSON.parse(raw) : {}
    } catch (_) { return {} }
  })
  const [globalHourPercentMap, setGlobalHourPercentMap] = useState(() => {
    try {
      const raw = window.localStorage.getItem(globalHourPercentMapStorageKey)
      return raw ? JSON.parse(raw) : {}
    } catch (_) { return {} }
  })
  const [selectedBloc6Date, setSelectedBloc6Date] = useState(() => {
    try {
      const raw = String(window.localStorage.getItem(bloc6SelectedDateStorageKey) || '').trim()
      return raw || null
    } catch (_) {
      return null
    }
  })

  const [plan, setPlan] = useState(null)
  const [monthlyGenerationResult, setMonthlyGenerationResult] = useState(null)
  const [loadingPlan, setLoadingPlan] = useState(false)
  const [generationStatus, setGenerationStatus] = useState('')
  const [monthlyAjaxMessage, setMonthlyAjaxMessage] = useState('')
  const [generationLogs, setGenerationLogs] = useState(() => {
    try {
      const raw = window.localStorage.getItem(generationLogsStorageKey)
      const parsed = raw ? JSON.parse(raw) : []
      return Array.isArray(parsed) ? parsed.slice(0, generationLogLimit) : []
    } catch (_) {
      return []
    }
  })
  const [generationNowMs, setGenerationNowMs] = useState(() => Date.now())
  const [error, setError] = useState('')
  const generationWatchdogRef = useRef(null)
  const monthlyAjaxMessageTimeoutRef = useRef(null)
  const plannerSnapshotHydratedRef = useRef(false)

  const [shiftPreset, setShiftPreset] = useState('random')
  const [absenceAgent, setAbsenceAgent] = useState('')
  const [absenceDate, setAbsenceDate] = useState('')
  const [dragEntryId, setDragEntryId] = useState(null)
  const [importFile, setImportFile] = useState(null)
  const [importStatus, setImportStatus] = useState('')
  const [hoursImportStatus, setHoursImportStatus] = useState('')
  const [minAgentsImportStatus, setMinAgentsImportStatus] = useState('')
  const [editingAgentId, setEditingAgentId] = useState(null)
  const [editingAgentTaskIds, setEditingAgentTaskIds] = useState([])
  const [savedHourModel, setSavedHourModel] = useState(null)
  const [matrixFilterDate, setMatrixFilterDate] = useState(null)
  const [planningConditions, setPlanningConditions] = useState({
    c1: true,
    c2: true,
    c3: true,
    c4: true,
    c5: true,
    c6: true,
    c7: true,
    c8: true
  })
  const [showAllAgents, setShowAllAgents] = useState(false)
  const [showAllShiftRules, setShowAllShiftRules] = useState(false)
  const [copiedSlotData, setCopiedSlotData] = useState(null)
  const [conditionsVisible, setConditionsVisible] = useState(true)
  const [conditionsCheckVisible, setConditionsCheckVisible] = useState(true)
  const [bloc6Visible, setBloc6Visible] = useState(true)
  const [cellContextMenu, setCellContextMenu] = useState(null)
  const contextMenuRef = useRef(null)

  const shiftRules = [
    'C1: Couverture prioritaire et continue sur 08h00-20h00, sans creneau non couvert, blocs A 08h00-12h00, B 11h00-15h00, C 16h00-20h00, D 12h00-17h00, E 13h00-17h00, F 14h00-18h00, G 09h00-13h00.',
    'C2: Exactement 2 jours OFF par semaine et par agent (ni plus ni moins, max 5 jours travailles).',
    'C3: Tous les dimanches, strictement (non negociable) 3 agents travaillent en continu (5h par agent) de 08h00 a 13h00, sans pause.',
    'C4: Force le respect des Total min agents par heure de Bloc 6.',
    'C5: Shift continu sans heure vide, 4H attachees minimum, cible moyenne 8H attachees par jour. Un agent peut travailler 4H, 5H, 6H, 7H, 9H ou 10H en shift continu.',
    'C6: Max 6h consecutives sans pause; pause 1h seulement sur 11h00-12h00, 12h00-13h00, 14h00-15h00, 15h00-16h00, pause inseree dans un bloc continu. Une seule pause par jour pour chaque agent, max 4 pauses dejeuner simultanees.',
    'C7: Respect strict des objectifs journaliers Bloc 5 avec marge 10% et activer des renforts si imperativement l objectif journalier depasse 120H, limite a 4 agents max. Plafonner les renforts a 10 jours/mois maximum. Ajout 1 ou 2 heure supplementaire au shift continu de C5 pour atteindre objectif journalier.',
    'C8: Mode ETP/capacite quotidienne : la cible quotidienne est interpretee en nombre d agents requis.',
  ]

  const buildPlanningConditionsPayload = (businessConditions) => {
    const mappedFlags = {
      c1_coverage_active: businessConditions.c1 === true,
      c3_weekly_off: businessConditions.c2 === true,
      c10_sunday_three_agents_0800_1300: businessConditions.c3 === true,
      c8_bloc6_priority_staggered: businessConditions.c4 === true,
      c5_eight_hours_day: businessConditions.c5 === true,
      c4_max_6h_with_break: businessConditions.c6 === true,
      c2_strict_daily_target: businessConditions.c7 === true,
      c6_auto_reinforcement: businessConditions.c7 === true,
      c7_daily_etp: businessConditions.c8 === true,
    }

    return Object.fromEntries(
      Object.entries(mappedFlags).filter(([, enabled]) => enabled === true)
    )
  }

  function buildGenerationLogLines(planData) {
    // Keep the generation journal concise: status/error row only.
    return []
  }

  const dailyGenerationLogRows = useMemo(() => {
    const rows = []
    generationLogs
      .filter((entry) => String(entry?.scope || '') === 'daily')
      .forEach((entry) => {
      rows.push({
        rowKey: entry.id,
        clickedAtMs: entry.clickedAtMs,
        durationMs: entry.durationMs,
        status: entry.status,
        axiosCode: entry.axiosCode,
        httpStatus: entry.httpStatus,
        detail: entry.detail || '-'
      })

      const extraLines = (Array.isArray(entry.logLines) ? entry.logLines : [])
        .map((line) => formatGenerationDetail(line))
        .filter((line) => !shouldHideGenerationLogLine(line))
      extraLines.forEach((line, index) => {
        rows.push({
          rowKey: `${entry.id}_line_${index}`,
          clickedAtMs: entry.clickedAtMs,
          durationMs: null,
          status: 'log',
          axiosCode: '',
          httpStatus: '',
          detail: line
        })
      })
      })

    const limitedRows = rows.slice(0, generationLogLimit)
    while (limitedRows.length < generationLogLimit) {
      const idx = limitedRows.length + 1
      limitedRows.push({
        rowKey: `empty_${idx}`,
        clickedAtMs: null,
        durationMs: null,
        status: '-',
        axiosCode: '-',
        httpStatus: '-',
        detail: '-'
      })
    }

    return limitedRows
  }, [generationLogs, generationLogLimit])

  function getFirstPlanDate(planData) {
    if (!planData?.schedule?.length) return null
    const uniqueDates = Array.from(new Set(planData.schedule.map((slot) => String(slot?.date || '')))).filter(Boolean)
    if (!uniqueDates.length) return null
    uniqueDates.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))
    return uniqueDates[0]
  }

  const saveLastPlanId = (planId) => {
    try {
      const value = String(planId || '').trim()
      if (value) window.localStorage.setItem(lastPlanIdStorageKey, value)
      else window.localStorage.removeItem(lastPlanIdStorageKey)
    } catch (_) {
      // ignore storage issues
    }
  }

  const readLastPlanId = () => {
    try {
      const value = String(window.localStorage.getItem(lastPlanIdStorageKey) || '').trim()
      return value || null
    } catch (_) {
      return null
    }
  }

  const savePlannerSnapshot = (snapshot) => {
    try {
      if (!snapshot || !snapshot.plan_id) {
        window.localStorage.removeItem(lastPlannerSnapshotStorageKey)
        return
      }
      window.localStorage.setItem(lastPlannerSnapshotStorageKey, JSON.stringify(snapshot))
    } catch (_) {
      // ignore storage issues
    }
  }

  const readPlannerSnapshot = () => {
    try {
      const raw = window.localStorage.getItem(lastPlannerSnapshotStorageKey)
      if (!raw) return null
      const parsed = JSON.parse(raw)
      return parsed && parsed.plan_id ? parsed : null
    } catch (_) {
      return null
    }
  }

  const applyLoadedPlanState = (nextPlan) => {
    if (!nextPlan?.plan_id) return
    setMonthlyGenerationResult(nextPlan)
    setPlan(nextPlan?.schedule?.length ? nextPlan : null)
    setMatrixFilterDate(getFirstPlanDate(nextPlan))

    const nextYear = Number(nextPlan?.year)
    const nextMonth = Number(nextPlan?.month)
    if (Number.isFinite(nextYear) && nextYear > 0) setYear(nextYear)
    if (Number.isFinite(nextMonth) && nextMonth >= 1 && nextMonth <= 12) setMonth(nextMonth)
  }

  useEffect(() => {
    try {
      const rawSavedModel = window.localStorage.getItem(savedHourModelStorageKey)
      if (rawSavedModel) setSavedHourModel(JSON.parse(rawSavedModel))

      const snapshot = readPlannerSnapshot()
      if (snapshot?.plan_id) {
        applyLoadedPlanState(snapshot)
        saveLastPlanId(snapshot.plan_id)
      }
      plannerSnapshotHydratedRef.current = true
    } catch (_) {
      // ignore corrupted local model
      plannerSnapshotHydratedRef.current = true
    }
    reloadData()
  }, [])

  async function loadLatestPlan() {
    const localSnapshot = readPlannerSnapshot()

    const storedPlanId = readLastPlanId()
    if (storedPlanId) {
      try {
        const storedPlan = await getPlan(storedPlanId)
        if (storedPlan?.plan_id) {
          applyLoadedPlanState(storedPlan)
          savePlannerSnapshot(storedPlan)
          return storedPlan
        }
      } catch (_) {
        // fallback to history lookup
      }
    }

    const history = await getHistory()
    if (history && history.length > 0) {
      const sortedHistory = [...history].sort((a, b) => {
        const ta = Date.parse(String(a?.generated_at || ''))
        const tb = Date.parse(String(b?.generated_at || ''))
        return (Number.isFinite(tb) ? tb : 0) - (Number.isFinite(ta) ? ta : 0)
      })
      const latestPlan = await getPlan(sortedHistory[0].plan_id)
      applyLoadedPlanState(latestPlan)
      saveLastPlanId(latestPlan?.plan_id)
      savePlannerSnapshot(latestPlan)
      return latestPlan
    }

    if (localSnapshot?.plan_id) {
      applyLoadedPlanState(localSnapshot)
      saveLastPlanId(localSnapshot.plan_id)
      return localSnapshot
    }

    setPlan(null)
    setMonthlyGenerationResult(null)
    setMatrixFilterDate(null)
    saveLastPlanId('')
    savePlannerSnapshot(null)
    return null
  }

  useEffect(() => {
    if (!plannerSnapshotHydratedRef.current) return
    if (!monthlyGenerationResult?.plan_id) return
    savePlannerSnapshot(monthlyGenerationResult)
    saveLastPlanId(monthlyGenerationResult.plan_id)
  }, [monthlyGenerationResult])

  useEffect(() => {
    try {
      if (savedHourModel) window.localStorage.setItem(savedHourModelStorageKey, JSON.stringify(savedHourModel))
      else window.localStorage.removeItem(savedHourModelStorageKey)
    } catch (_) {
      // ignore storage issues
    }
  }, [savedHourModel])

  useEffect(() => {
    try {
      if (Object.keys(demandMap).length > 0)
        window.localStorage.setItem(demandMapStorageKey, JSON.stringify(demandMap))
      else
        window.localStorage.removeItem(demandMapStorageKey)
    } catch (_) {
      // ignore storage issues
    }
  }, [demandMap])

  useEffect(() => {
    try {
      if (Object.keys(minAgentsMap).length > 0)
        window.localStorage.setItem(minAgentsMapStorageKey, JSON.stringify(minAgentsMap))
      else
        window.localStorage.removeItem(minAgentsMapStorageKey)
    } catch (_) {
      // ignore storage issues
    }
  }, [minAgentsMap])

  useEffect(() => {
    try {
      if (Object.keys(globalHourPercentMap).length > 0)
        window.localStorage.setItem(globalHourPercentMapStorageKey, JSON.stringify(globalHourPercentMap))
      else
        window.localStorage.removeItem(globalHourPercentMapStorageKey)
    } catch (_) {
      // ignore storage issues
    }
  }, [globalHourPercentMap])

  useEffect(() => {
    try {
      window.localStorage.setItem(absenceRateStorageKey, String(absenceRate ?? '0'))
    } catch (_) {
      // ignore storage issues
    }
  }, [absenceRate])

  useEffect(() => {
    try {
      window.localStorage.setItem(chatLineCotStorageKey, String(chatLineCot ?? '0'))
    } catch (_) {
      // ignore storage issues
    }
  }, [chatLineCot])

  useEffect(() => {
    try {
      if (!monthlyGenerationResult?.plan_id && !plan?.plan_id) return
      if (selectedBloc6Date) window.localStorage.setItem(bloc6SelectedDateStorageKey, selectedBloc6Date)
      else window.localStorage.removeItem(bloc6SelectedDateStorageKey)
    } catch (_) {
      // ignore storage issues
    }
  }, [selectedBloc6Date, monthlyGenerationResult, plan])

  useEffect(() => {
    try {
      window.localStorage.setItem(bloc6ActiveDayStorageKey, String(activeDemandDay))
    } catch (_) {
      // ignore storage issues
    }
  }, [activeDemandDay])

  useEffect(() => {
    try {
      if (generationLogs.length > 0)
        window.localStorage.setItem(
          generationLogsStorageKey,
          JSON.stringify(generationLogs.slice(0, generationLogLimit))
        )
      else
        window.localStorage.removeItem(generationLogsStorageKey)
    } catch (_) {
      // ignore storage issues
    }
  }, [generationLogs, generationLogLimit, generationLogsStorageKey])

  useEffect(() => {
    const closeContextMenu = (e) => {
      if (contextMenuRef.current && e?.target instanceof Node && contextMenuRef.current.contains(e.target)) {
        return
      }
      setCellContextMenu(null)
    }
    const onKeyDown = (e) => {
      if (e.key === 'Escape') setCellContextMenu(null)
    }
    window.addEventListener('mousedown', closeContextMenu)
    window.addEventListener('scroll', closeContextMenu, true)
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('mousedown', closeContextMenu)
      window.removeEventListener('scroll', closeContextMenu, true)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [])

  useEffect(() => {
    return () => {
      if (generationWatchdogRef.current) {
        window.clearTimeout(generationWatchdogRef.current)
        generationWatchdogRef.current = null
      }
      if (monthlyAjaxMessageTimeoutRef.current) {
        window.clearTimeout(monthlyAjaxMessageTimeoutRef.current)
        monthlyAjaxMessageTimeoutRef.current = null
      }
    }
  }, [])

  useEffect(() => {
    if (monthlyAjaxMessageTimeoutRef.current) {
      window.clearTimeout(monthlyAjaxMessageTimeoutRef.current)
      monthlyAjaxMessageTimeoutRef.current = null
    }

    if (!monthlyAjaxMessage) return undefined

    monthlyAjaxMessageTimeoutRef.current = window.setTimeout(() => {
      setMonthlyAjaxMessage('')
      monthlyAjaxMessageTimeoutRef.current = null
    }, 10000)

    return () => {
      if (monthlyAjaxMessageTimeoutRef.current) {
        window.clearTimeout(monthlyAjaxMessageTimeoutRef.current)
        monthlyAjaxMessageTimeoutRef.current = null
      }
    }
  }, [monthlyAjaxMessage])

  useEffect(() => {
    if (!loadingPlan) return undefined

    const intervalId = window.setInterval(() => {
      const now = Date.now()
      setGenerationNowMs(now)
      const hasTimedOut = generationLogs.some((entry) => {
        if (entry.status !== 'pending') return false
        const startedAt = Number(entry.clickedAtMs)
        const timeoutMs = getGenerationUiTimeoutMs(entry.scope)
        return Number.isFinite(startedAt) && now - startedAt >= timeoutMs
      })
      if (!hasTimedOut) return

      setGenerationLogs((prev) => prev.map((entry) => {
        if (entry.status !== 'pending') return entry
        const startedAt = Number(entry.clickedAtMs)
        const timeoutMs = getGenerationUiTimeoutMs(entry.scope)
        const timeoutLabel = getGenerationUiTimeoutLabel(entry.scope)
        if (!Number.isFinite(startedAt) || now - startedAt < timeoutMs) return entry
        return {
          ...entry,
          status: 'timeout',
          axiosCode: entry.axiosCode || 'UI_TIMEOUT',
          httpStatus: entry.httpStatus || '',
          detail: entry.detail || `Le frontend a depasse ${timeoutLabel} sans reponse exploitable.`,
          durationMs: now - startedAt
        }
      }))
      setLoadingPlan(false)
      setGenerationStatus('')
      const activePendingEntry = generationLogs.find((entry) => entry.status === 'pending')
      const timeoutLabel = getGenerationUiTimeoutLabel(activePendingEntry?.scope)
      setError(`Generation trop longue: la requete a depasse ${timeoutLabel}. Verifiez le backend puis relancez.`)
    }, 1000)

    return () => {
      window.clearInterval(intervalId)
    }
  }, [loadingPlan, generationLogs])

  useEffect(() => {
    if (loadingPlan) return
    const hasPending = generationLogs.some((entry) => entry.status === 'pending')
    if (!hasPending) return
    setGenerationLogs((prev) => prev.map((entry) => {
      if (entry.status !== 'pending') return entry
      const startedAt = Number(entry.clickedAtMs)
      const now = Date.now()
      return {
        ...entry,
        status: 'timeout',
        axiosCode: entry.axiosCode || 'UI_ABORT',
        detail: entry.detail || 'Generation interrompue cote interface.',
        durationMs: Number.isFinite(startedAt) ? Math.max(0, now - startedAt) : entry.durationMs
      }
    }))
  }, [loadingPlan, generationLogs])

  async function reloadData() {
    try {
      const [tasksData, agentsData] = await Promise.all([getTasks(), getAgents()])
      setTasks(tasksData)
      setAgents(agentsData)
      try {
        await loadLatestPlan()
      } catch (_) {
        // no plan history yet, ignore
      }
    } catch (e) {
      setError('Impossible de charger les donnees API. Verifier le backend.')
    }
  }

  function updateDayHour(day, key, value) {
    setDayHours((prev) => ({
      ...prev,
      [day]: {
        ...prev[day],
        [key]: Number(value)
      }
    }))
  }

  async function handleAddTask() {
    if (!taskName.trim()) return

    const base = {
      name: taskName.trim(),
      color: randomColor(),
      min_start_agents: 0,
      min_end_agents: 0,
      fixed_windows: null
    }

    const n = normalizeTaskName(taskName)
    if (n.includes('reserve')) {
      base.min_start_agents = 2
      base.min_end_agents = 2
    }
    if (n.includes('recherche')) {
      base.min_start_agents = Math.max(base.min_start_agents, 2)
      base.min_end_agents = Math.max(base.min_end_agents, 2)
    }
    if (n.includes('reception')) {
      base.min_start_agents = Math.max(base.min_start_agents, 3)
      base.min_end_agents = Math.max(base.min_end_agents, 3)
    }
    if (n.includes('retard')) {
      base.min_start_agents = Math.max(base.min_start_agents, 1)
      base.min_end_agents = Math.max(base.min_end_agents, 1)
    }
    if (n.includes('chat')) {
      base.fixed_windows = [
        { start: 8, end: 14, agents: 1 },
        { start: 15, end: 20, agents: 1 }
      ]
    }
    if (n.includes('cot')) {
      base.fixed_windows = [
        { start: 8, end: 14, agents: 1 },
        { start: 14, end: 20, agents: 1 }
      ]
    }
    if (n.includes('astreinte')) {
      base.fixed_windows = [{ start: 8, end: 10, agents: 1 }]
    }

    try {
      await addTask(base)
      setTaskName('')
      await reloadData()
    } catch (e) {
      setError(e?.response?.data?.detail || 'Ajout de tache impossible')
    }
  }

  function startEditTask(task) {
    setEditingTaskId(task.id)
    setEditingTaskName(task.name)
  }

  function cancelEditTask() {
    setEditingTaskId(null)
    setEditingTaskName('')
  }

  async function saveEditTask(taskId) {
    if (!editingTaskName.trim()) return
    try {
      await updateTask(taskId, { name: editingTaskName.trim() })
      await reloadData()
      cancelEditTask()
    } catch (e) {
      setError(e?.response?.data?.detail || 'Modification task impossible')
    }
  }

  async function handleDeleteTask(task) {
    const confirmed = window.confirm(`Supprimer la tache ${displayTaskName(task.name)} ?`)
    if (!confirmed) return
    try {
      await deleteTask(task.id)
      if (editingTaskId === task.id) cancelEditTask()
      await reloadData()
    } catch (e) {
      setError(e?.response?.data?.detail || 'Suppression task impossible')
    }
  }

  async function handleAddAgent() {
    if (!agentName.trim()) return
    try {
      await addAgent({
        name: agentName.trim(),
        max_end_hour: null,
        monthly_target_hours: 160,
        task_ids: selectedTaskIds
      })
      setAgentName('')
      setSelectedTaskIds([])
      await reloadData()
    } catch (e) {
      setError(e?.response?.data?.detail || 'Ajout agent impossible')
    }
  }

  function startEditAgentTasks(agent) {
    setEditingAgentId(agent.id)
    setEditingAgentTaskIds(agent.task_ids || [])
  }

  function cancelEditAgentTasks() {
    setEditingAgentId(null)
    setEditingAgentTaskIds([])
  }

  async function saveEditAgentTasks(agentId) {
    try {
      await updateAgent(agentId, { task_ids: editingAgentTaskIds })
      await reloadData()
      cancelEditAgentTasks()
    } catch (e) {
      setError(e?.response?.data?.detail || 'Modification des tasks agent impossible')
    }
  }

  async function handleDeleteAgent(agent) {
    const confirmed = window.confirm(`Supprimer l'agent ${agent.name} ?`)
    if (!confirmed) return
    try {
      await deleteAgent(agent.id)
      if (editingAgentId === agent.id) cancelEditAgentTasks()
      await reloadData()
    } catch (e) {
      setError(e?.response?.data?.detail || 'Suppression agent impossible')
    }
  }

  function setDemand(taskId, day, hour, percent) {
    const key = `${taskId}_${day}_${hour}`
    setDemandMap((prev) => ({ ...prev, [key]: Number(percent) }))
  }

  function getDemand(taskId, day, hour) {
    const key = `${taskId}_${day}_${hour}`
    if (demandMap[key] !== undefined) return demandMap[key]

    const raw = Number(hour)
    if (raw > 24) {
      const hourKey = `${taskId}_${day}_${Math.floor(raw / 60)}`
      const minuteHourKey = `${taskId}_${day}_${Math.floor(raw / 60) * 60}`
      if (demandMap[minuteHourKey] !== undefined) return demandMap[minuteHourKey]
      if (demandMap[hourKey] !== undefined) return demandMap[hourKey]
    }
    return 0
  }

  function setMinAgents(taskId, day, hour, count) {
    const key = `${taskId}_${day}_${hour}`
    const safe = Math.max(0, Number(count) || 0)
    setMinAgentsMap((prev) => ({ ...prev, [key]: safe }))
  }

  function getMinAgents(taskId, day, hour) {
    const key = `${taskId}_${day}_${hour}`
    if (minAgentsMap[key] !== undefined) return Number(minAgentsMap[key]) || 0

    const raw = Number(hour)
    if (raw > 24) {
      const hourKey = `${taskId}_${day}_${Math.floor(raw / 60)}`
      const minuteHourKey = `${taskId}_${day}_${Math.floor(raw / 60) * 60}`
      if (minAgentsMap[minuteHourKey] !== undefined) return Number(minAgentsMap[minuteHourKey]) || 0
      if (minAgentsMap[hourKey] !== undefined) return Number(minAgentsMap[hourKey]) || 0
    }
    return 0
  }

  function getGlobalHourPercent(dateStr, hour) {
    const dateValue = String(dateStr || '')
    const hourValue = Number(hour)
    if (!dateValue || !Number.isFinite(hourValue)) return 0
    const directKey = `${dateValue}_${hourValue}`
    if (globalHourPercentMap[directKey] !== undefined) return Number(globalHourPercentMap[directKey]) || 0

    const sameHourKey = Object.keys(globalHourPercentMap).find((key) => {
      const [storedDate, storedHour] = String(key || '').split('_')
      return Boolean(storedDate) && Number(storedHour) === hourValue
    })
    if (sameHourKey && globalHourPercentMap[sameHourKey] !== undefined) {
      return Number(globalHourPercentMap[sameHourKey]) || 0
    }

    if (hourValue > 24) {
      const fallbackHour = Math.floor(hourValue / 60)
      const hourKey = `${dateValue}_${fallbackHour}`
      const minuteHourKey = `${dateValue}_${fallbackHour * 60}`
      if (globalHourPercentMap[minuteHourKey] !== undefined) return Number(globalHourPercentMap[minuteHourKey]) || 0
      if (globalHourPercentMap[hourKey] !== undefined) return Number(globalHourPercentMap[hourKey]) || 0

      const sameFallbackKey = Object.keys(globalHourPercentMap).find((key) => {
        const [, storedHour] = String(key || '').split('_')
        return Number(storedHour) === fallbackHour || Number(storedHour) === fallbackHour * 60
      })
      if (sameFallbackKey && globalHourPercentMap[sameFallbackKey] !== undefined) {
        return Number(globalHourPercentMap[sameFallbackKey]) || 0
      }
    }

    return 0
  }

  function setGlobalHourPercent(dateStr, hour, percent) {
    const dateValue = String(dateStr || '')
    const hourValue = Number(hour)
    if (!dateValue || !Number.isFinite(hourValue)) return
    const safe = Math.max(0, Math.min(100, Number(percent) || 0))
    const daysInMonth = new Date(Number(year), Number(month), 0).getDate()
    const monthDateKeys = Array.from({ length: daysInMonth }, (_, idx) => {
      const day = idx + 1
      return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}_${hourValue}`
    })

    setGlobalHourPercentMap((prev) => {
      const next = { ...prev }
      monthDateKeys.forEach((key) => {
        next[key] = safe
      })
      return next
    })
  }

  function getActiveAgentsForDate(dateStr) {
    const dateValue = String(dateStr || '')
    if (!dateValue) return 0

    const summaryRows = Array.isArray(monthlyGenerationResult?.planning_rows)
      ? monthlyGenerationResult.planning_rows
      : (Array.isArray(plan?.planning_rows) ? plan.planning_rows : null)
    const summaryRow = Array.isArray(summaryRows)
      ? summaryRows.find((row) => String(row?.date || '') === dateValue)
      : null

    if (summaryRow) {
      const explicitActiveAgents = Number(summaryRow?.active_agents ?? summaryRow?.activeAgents)
      if (Number.isFinite(explicitActiveAgents) && explicitActiveAgents > 0) {
        return Math.max(0, explicitActiveAgents)
      }

      const sourcePerAgent = summaryRow?.per_agent && typeof summaryRow.per_agent === 'object'
        ? summaryRow.per_agent
        : (summaryRow?.perAgent && typeof summaryRow.perAgent === 'object' ? summaryRow.perAgent : {})
      return Object.values(sourcePerAgent).filter((value) => Number(value) > 0).length
    }

    const scheduleToUse = monthlyGenerationResult?.schedule?.length
      ? monthlyGenerationResult.schedule
      : (plan?.schedule?.length ? plan.schedule : [])
    if (!scheduleToUse.length) return 0

    return new Set(
      scheduleToUse
        .filter((slot) => String(slot?.date || '') === dateValue && String(slot?.slot_type || '') === 'work')
        .map((slot) => canonicalPlanningAgentName(String(slot?.agent_name || '')))
        .filter(Boolean)
    ).size
  }

  function getDailyAvailableHoursForDate(dateStr) {
    const dateValue = String(dateStr || '')
    if (!dateValue) return 0

    const summaryRows = Array.isArray(monthlyGenerationResult?.planning_rows)
      ? monthlyGenerationResult.planning_rows
      : (Array.isArray(plan?.planning_rows) ? plan.planning_rows : [])
    const summaryRow = summaryRows.find((row) => String(row?.date || '') === dateValue)
    if (summaryRow) {
      const directTotal = Number(summaryRow?.generated_total ?? summaryRow?.generatedTotal)
      if (Number.isFinite(directTotal) && directTotal > 0) {
        return Math.max(0, Math.round(directTotal))
      }

      const sourcePerAgent = summaryRow?.per_agent && typeof summaryRow.per_agent === 'object'
        ? summaryRow.per_agent
        : (summaryRow?.perAgent && typeof summaryRow.perAgent === 'object' ? summaryRow.perAgent : {})
      const fallbackTotal = Object.values(buildCanonicalPerAgentMap(sourcePerAgent)).reduce(
        (sum, value) => sum + (Number(value) || 0),
        0
      )
      return Math.max(0, Math.round(fallbackTotal))
    }

    const scheduleToUse = monthlyGenerationResult?.schedule?.length
      ? monthlyGenerationResult.schedule
      : (plan?.schedule?.length ? plan.schedule : [])
    const totalFromSchedule = scheduleToUse.reduce((sum, slot) => {
      if (String(slot?.slot_type || '') !== 'work') return sum
      if (String(slot?.date || '') !== dateValue) return sum
      return sum + 1
    }, 0)
    return Math.max(0, Math.round(totalFromSchedule))
  }

  function getRequiredAgentsDistributionForDate(dateStr) {
    const dateValue = String(dateStr || '')
    if (!dateValue) return {}

    const dayIndex = dayIndexFromDate(dateValue)
    const hours = getDayHoursFromBlock2(dayIndex)
      .map((hour) => Number(hour))
      .filter((hour) => Number.isFinite(hour))

    if (!hours.length) return {}

    const activeAgents = getActiveAgentsForDate(dateValue)
    if (activeAgents <= 0) {
      return Object.fromEntries(hours.map((hour) => [hour, 0]))
    }

    return Object.fromEntries(hours.map((hour) => {
      const pct = Math.max(0, Number(getGlobalHourPercent(dateValue, hour)) || 0)
      if (pct <= 0) return [hour, 0]
      return [hour, Math.max(0, Math.min(activeAgents, Math.floor((activeAgents * pct) / 100)))]
    }))
  }

  function getRequiredAgentsForDateHour(dateStr, hour) {
    const distribution = getRequiredAgentsDistributionForDate(dateStr)
    const hourValue = Number(hour)
    if (!Number.isFinite(hourValue)) return 0
    return Math.max(0, Number(distribution[hourValue]) || 0)
  }

  function getExplicitTaskMinAgentsDistribution(dateStr, hour, taskList = sortTasksByOrder(tasks)) {
    const dateValue = String(dateStr || '')
    const hourValue = Number(hour)
    if (!dateValue || !Number.isFinite(hourValue)) return {}

    const dayIndex = dayIndexFromDate(dateValue)
    const normalizedTasks = (Array.isArray(taskList) ? taskList : []).filter(Boolean)
    if (!normalizedTasks.length) return {}

    const distribution = {}
    normalizedTasks.forEach((task) => {
      distribution[String(task.id)] = Math.max(0, Number(getMinAgents(task.id, dayIndex, hourValue)) || 0)
    })
    return distribution
  }

  function getTaskMinAgentsDistribution(dateStr, hour, taskList = sortTasksByOrder(tasks)) {
    const dateValue = String(dateStr || '')
    const hourValue = Number(hour)
    if (!dateValue || !Number.isFinite(hourValue)) return {}

    const dayIndex = dayIndexFromDate(dateValue)
    const requiredAgents = Math.max(0, Number(getRequiredAgentsForDateHour(dateValue, hourValue)) || 0)
    const normalizedTasks = (Array.isArray(taskList) ? taskList : []).filter(Boolean)
    if (!normalizedTasks.length) return {}

    const items = normalizedTasks.map((task, index) => ({
      task,
      index,
      pct: Math.max(0, Number(getDemand(task.id, dayIndex, hourValue)) || 0),
      fallbackMin: Math.max(0, Number(getMinAgents(task.id, dayIndex, hourValue)) || 0)
    }))

    const tasksWithPct = items.filter((item) => item.pct > 0)
    if (requiredAgents <= 0) {
      return Object.fromEntries(items.map((item) => [String(item.task.id), 0]))
    }

    if (!tasksWithPct.length) {
      const fallbackDistribution = {}
      items.forEach((item) => {
        fallbackDistribution[String(item.task.id)] = item.fallbackMin
      })
      return fallbackDistribution
    }

    const allocations = items.map((item) => {
      const raw = item.pct > 0 ? (requiredAgents * item.pct) / 100 : 0
      const base = Math.floor(raw)
      return {
        ...item,
        allocated: base,
        remainder: raw - base
      }
    })

    let delta = requiredAgents - allocations.reduce((sum, item) => sum + item.allocated, 0)
    if (delta > 0) {
      const ordered = allocations
        .filter((item) => item.pct > 0)
        .sort((a, b) => b.remainder - a.remainder || b.pct - a.pct || a.index - b.index)
      let cursor = 0
      while (delta > 0 && ordered.length) {
        ordered[cursor % ordered.length].allocated += 1
        delta -= 1
        cursor += 1
      }
    } else if (delta < 0) {
      const ordered = allocations
        .filter((item) => item.allocated > 0)
        .sort((a, b) => a.remainder - b.remainder || a.pct - b.pct || b.index - a.index)
      let cursor = 0
      while (delta < 0 && ordered.length) {
        const candidate = ordered[cursor % ordered.length]
        if (candidate.allocated > 0) {
          candidate.allocated -= 1
          delta += 1
        }
        cursor += 1
        if (cursor > ordered.length * Math.max(1, requiredAgents)) break
      }
    }

    const distribution = {}
    allocations.forEach((item) => {
      distribution[String(item.task.id)] = Math.max(0, Number(item.allocated) || 0)
    })
    return distribution
  }

  function getComputedTaskMinAgents(taskId, dateStr, hour) {
    const distribution = getTaskMinAgentsDistribution(dateStr, hour)
    if (distribution[String(taskId)] !== undefined) return Number(distribution[String(taskId)]) || 0

    const dateValue = String(dateStr || '')
    if (!dateValue) return 0
    const dayIndex = dayIndexFromDate(dateValue)
    const taskPct = Math.max(0, Number(getDemand(taskId, dayIndex, hour)) || 0)
    const requiredAgents = getRequiredAgentsForDateHour(dateValue, hour)
    if (requiredAgents <= 0 && taskPct <= 0) return Number(getMinAgents(taskId, dayIndex, hour)) || 0
    return Math.max(0, Math.round((requiredAgents * taskPct) / 100))
  }

  function getTotalMinAgentsForDateHour(dateStr, hour) {
    return sortTasksByOrder(tasks).reduce(
      (sum, task) => sum + (Number(getComputedTaskMinAgents(task.id, dateStr, hour)) || 0),
      0
    )
  }

  function evaluateDailyCoverageAgainstBloc6(scheduleEntries) {
    const entries = Array.isArray(scheduleEntries) ? scheduleEntries : []
    const workCountByDateHour = {}

    entries.forEach((entry) => {
      if (String(entry?.slot_type || '') !== 'work') return
      const dateValue = String(entry?.date || '')
      const hourValue = normalizeHourBucket(entry?.hour)
      if (!dateValue || !Number.isFinite(hourValue)) return
      const key = `${dateValue}_${hourValue}`
      workCountByDateHour[key] = Number(workCountByDateHour[key] || 0) + 1
    })

    const violations = []
    let totalGap = 0
    planningDateAgentRows.forEach((row) => {
      const dateValue = String(row?.date || '')
      if (!dateValue) return
      const dayIndex = dayIndexFromDate(dateValue)
      getDayHoursFromBlock2(dayIndex).forEach((hour) => {
        const hourValue = Number(hour)
        if (!Number.isFinite(hourValue)) return
        const required = Number(getTotalMinAgentsForDateHour(dateValue, hourValue)) || 0
        const actual = Number(workCountByDateHour[`${dateValue}_${hourValue}`] || 0)
        if (actual === required) return
        const gap = Math.abs(required - actual)
        totalGap += gap
        if (actual < required) {
          violations.push(`${formatIsoDateToDdMm(dateValue)} ${toHourLabel(hourValue)}: requis ${required}, planifie ${actual}, manque ${required - actual}`)
          return
        }
        violations.push(`${formatIsoDateToDdMm(dateValue)} ${toHourLabel(hourValue)}: requis ${required}, planifie ${actual}, surplus ${actual - required}`)
      })
    })

    return {
      totalShortage: totalGap,
      violations,
      isStrictlySatisfied: totalGap === 0
    }
  }

  function evaluateDailyFeasibilityAgainstBloc6() {
    const impossibleDays = []

    planningDateAgentRows.forEach((row) => {
      const dateValue = String(row?.date || '')
      if (!dateValue) return
      const dayIndex = dayIndexFromDate(dateValue)
      const availableTotal = Math.max(0, Number(row?.generatedTotal || 0))
      const requiredTotal = getDayHoursFromBlock2(dayIndex).reduce((sum, hour) => {
        const hourValue = Number(hour)
        if (!Number.isFinite(hourValue)) return sum
        return sum + (Number(getTotalMinAgentsForDateHour(dateValue, hourValue)) || 0)
      }, 0)

      if (requiredTotal > availableTotal) {
        impossibleDays.push(
          `${formatIsoDateToDdMm(dateValue)}: Total min Bloc 6 = ${requiredTotal}h, capacite planning mensuel = ${availableTotal}h, manque ${requiredTotal - availableTotal}h`
        )
      }
    })

    return {
      isFeasible: impossibleDays.length === 0,
      impossibleDays
    }
  }

  function calculateMinAgentsFromDemandForDay(dayIndex, demandSource = demandMap) {
    let dailyHours = 0

    if (plan?.config_snapshot?.daily_required_hours && Array.isArray(plan.config_snapshot.daily_required_hours)) {
      dailyHours = Number(plan.config_snapshot.daily_required_hours[dayIndex]) || 0
    } else if (monthlyHoursToPlan && monthlyHoursToPlan[dayIndex]) {
      dailyHours = Number(monthlyHoursToPlan[dayIndex]) || 0
    } else if (monthlyHoursIncludingAbsence && monthlyHoursIncludingAbsence[dayIndex]) {
      dailyHours = Number(monthlyHoursIncludingAbsence[dayIndex]) || 0
    } else if (monthlyHoursInput && monthlyHoursInput[dayIndex]) {
      dailyHours = Number(monthlyHoursInput[dayIndex]) || 0
    }

    if (dailyHours <= 0) return

    const etp = Math.round(dailyHours / 8)
    if (etp <= 0) return

    const hoursForDay = getDayHoursFromBlock2(dayIndex).map((h) => Number(h))
    const calculatedMinAgents = {}

    tasks.forEach((task) => {
      hoursForDay.forEach((hour) => {
        const key = `${task.id}_${dayIndex}_${hour}`
        const percentage = Math.max(0, Number(demandSource[key]) || 0)
        calculatedMinAgents[key] = Math.max(0, Math.round((etp * percentage) / 100))
      })
    })

    setMinAgentsMap((prev) => {
      const next = { ...prev }

      tasks.forEach((task) => {
        hoursForDay.forEach((hour) => {
          const key = `${task.id}_${dayIndex}_${hour}`
          const value = Number(calculatedMinAgents[key]) || 0
          if (value > 0) next[key] = value
          else delete next[key]
        })
      })

      return next
    })
  }

  function getDayHoursFromBlock2(dayIndex) {
    const isExceptionDay = Number(exceptionAgentCount) > 0 && Number(dayIndex) === Number(exceptionDayOfWeek)
    const start = isExceptionDay ? timeValueToHour(exceptionStart) : Number(dayHours[dayIndex]?.start ?? 8)
    const end = isExceptionDay ? timeValueToHour(exceptionEnd) : Number(dayHours[dayIndex]?.end ?? 20)
    return hourRange(start, end)
  }

  function handleAddHourModel(sourceHour) {
    const srcDay = selectedBloc6Date ? dayIndexFromDate(selectedBloc6Date) : activeDemandDay
    const normalizedHour = Number(sourceHour)
    if (!Number.isFinite(normalizedHour)) return

    const cells = {}
    const minCells = {}
    tasks.forEach((task) => {
      cells[String(task.id)] = getDemand(task.id, srcDay, normalizedHour)
      minCells[String(task.id)] = getMinAgents(task.id, srcDay, normalizedHour)
    })

    setSavedHourModel({
      sourceDay: srcDay,
      sourceDayLabel: fullDayNames[srcDay] || dayNames[srcDay] || String(srcDay),
      sourceHour: normalizedHour,
      sourceHourLabel: toHourLabel(normalizedHour),
      cells,
      minCells
    })
    setError('')
  }

  function handleApplyHourModel() {
    if (!savedHourModel) {
      setError('Aucun modele horaire enregistre. Cliquez sur Ajout modele dans une heure.')
      return
    }

    const selectedDays = bloc6DayIndexes
      .filter((idx) => Boolean(hourModelTargetDays[idx]))
    const selectedHours = Object.keys(hourModelTargetHours)
      .filter((h) => Boolean(hourModelTargetHours[h]))
      .map((h) => Number(h))
      .filter((h) => Number.isFinite(h))

    if (!selectedDays.length || !selectedHours.length) {
      setError('Selection vide: choisissez au moins un jour et une heure pour appliquer le modele.')
      return
    }

    setDemandMap((prev) => {
      const next = { ...prev }

      selectedDays.forEach((dayIndex) => {
        const targetHours = getDayHoursFromBlock2(dayIndex)
        tasks.forEach((task) => {
          targetHours.forEach((h) => {
            if (!selectedHours.includes(Number(h))) return
            const targetKey = `${task.id}_${dayIndex}_${h}`
            next[targetKey] = savedHourModel.cells?.[String(task.id)] ?? 0
          })
        })
      })

      return next
    })

    setMinAgentsMap((prev) => {
      const next = { ...prev }

      selectedDays.forEach((dayIndex) => {
        const targetHours = getDayHoursFromBlock2(dayIndex)
        tasks.forEach((task) => {
          targetHours.forEach((h) => {
            if (!selectedHours.includes(Number(h))) return
            const targetKey = `${task.id}_${dayIndex}_${h}`
            next[targetKey] = Math.max(
              0,
              Number(savedHourModel.minCells?.[String(task.id)] ?? 0) || 0
            )
          })
        })
      })

      return next
    })

    setError('')
  }

  const bloc6SelectedDayIndex = useMemo(() => {
    if (selectedBloc6Date) return dayIndexFromDate(selectedBloc6Date)
    return activeDemandDay
  }, [selectedBloc6Date, activeDemandDay])

  const currentHours = useMemo(() => {
    return getDayHoursFromBlock2(bloc6SelectedDayIndex)
  }, [bloc6SelectedDayIndex, dayHours, exceptionAgentCount, exceptionDayOfWeek, exceptionStart, exceptionEnd])

  const modelTargetHourOptions = useMemo(() => {
    const set = new Set()
    bloc6DayIndexes.forEach((dayIndex) => {
      getDayHoursFromBlock2(dayIndex).forEach((h) => set.add(Number(h)))
    })
    return Array.from(set).sort((a, b) => a - b)
  }, [dayHours])

  useEffect(() => {
    setHourModelTargetHours((prev) => {
      const next = {}
      modelTargetHourOptions.forEach((h) => {
        const key = String(h)
        next[key] = prev[key] !== undefined ? prev[key] : true
      })
      return next
    })
  }, [modelTargetHourOptions])

  const daysInSelectedMonth = useMemo(() => {
    return new Date(Number(year), Number(month), 0).getDate()
  }, [year, month])

  const bloc6MonthDates = useMemo(() => {
    return Array.from({ length: daysInSelectedMonth }, (_, index) => {
      const day = index + 1
      return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`
    })
  }, [daysInSelectedMonth, year, month])

  const visibleMonthDayIndexes = useMemo(() => {
    return Array.from({ length: daysInSelectedMonth }, (_, index) => index)
  }, [daysInSelectedMonth])

  const totalMonthHours = useMemo(() => {
    return monthlyHoursInput.slice(0, daysInSelectedMonth).reduce((acc, value) => acc + (Number(value) || 0), 0)
  }, [monthlyHoursInput, daysInSelectedMonth])

  const safeAbsenceRate = useMemo(() => {
    const rate = Number(absenceRate)
    if (!Number.isFinite(rate)) return 0
    return Math.min(99, Math.max(0, rate))
  }, [absenceRate])

  const safeChatLineCot = useMemo(() => {
    const value = Number(chatLineCot)
    if (!Number.isFinite(value)) return 0
    return Math.max(0, value)
  }, [chatLineCot])

  const monthlyHoursIncludingAbsence = useMemo(() => {
    const divisor = 1 - (safeAbsenceRate / 100)
    if (divisor <= 0) return Array.from({ length: 31 }, () => 0)
    return monthlyHoursInput.map((v) => {
      const base = Number(v) || 0
      if (base <= 0) return 0
      return Math.round((base / divisor) * 100) / 100
    })
  }, [monthlyHoursInput, safeAbsenceRate])

  const totalMonthHoursIncludingAbsence = useMemo(() => {
    return monthlyHoursIncludingAbsence.slice(0, daysInSelectedMonth).reduce((acc, value) => acc + (Number(value) || 0), 0)
  }, [monthlyHoursIncludingAbsence, daysInSelectedMonth])

  const monthlyHoursToPlan = useMemo(() => {
    return monthlyHoursInput.map((value, index) => {
      const dayOfWeek = new Date(Number(year), Number(month) - 1, index + 1).getDay()
      const isSunday = dayOfWeek === 0
      if (isSunday) return 15

      const filledHours = Number(value) || 0
      if (filledHours <= 0 && safeChatLineCot <= 0) return 0
      const computed = filledHours + safeChatLineCot + (filledHours * (safeAbsenceRate / 100))
      return Math.round(computed * 100) / 100
    })
  }, [monthlyHoursInput, safeAbsenceRate, safeChatLineCot, year, month])

  const totalMonthHoursToPlan = useMemo(() => {
    return monthlyHoursToPlan.slice(0, daysInSelectedMonth).reduce((acc, value) => acc + (Number(value) || 0), 0)
  }, [monthlyHoursToPlan, daysInSelectedMonth])

  const totalMonthInteractions = useMemo(() => {
    return monthlyInteractionsInput.slice(0, daysInSelectedMonth).reduce((acc, value) => acc + (Number(value) || 0), 0)
  }, [monthlyInteractionsInput, daysInSelectedMonth])

  const visibleAgents = useMemo(() => {
    return showAllAgents ? agents : agents.slice(0, 5)
  }, [agents, showAllAgents])

  function updateMonthlyHours(index, value) {
    setMonthlyHoursInput((prev) => {
      const next = [...prev]
      next[index] = value
      return next
    })
  }

  function updateMonthlyInteractions(index, value) {
    setMonthlyInteractionsInput((prev) => {
      const next = [...prev]
      next[index] = value
      return next
    })
  }

  function resolveShiftOptions(preset) {
    if (preset === '8_17') return [{ start: 8, end: 17 }]
    if (preset === '830_1730') return [{ start: 8, end: 17 }]
    if (preset === '10_19') return [{ start: 10, end: 19 }]
    return shiftOptionsRandom
  }

  async function handleGeneratePlan() {
    if (loadingPlan) return
    const uiTimeoutMs = getGenerationUiTimeoutMs('monthly')
    const uiTimeoutLabel = getGenerationUiTimeoutLabel('monthly')
    const startedAt = Date.now()
    const attemptId = `${startedAt}_${Math.random().toString(36).slice(2, 8)}`
    let finalized = false
    const baseAttempt = {
      id: attemptId,
      scope: 'monthly',
      clickedAtMs: startedAt,
      durationMs: null,
      status: 'pending',
      axiosCode: '',
      httpStatus: '',
      detail: '',
      logLines: []
    }

    const updateAttempt = (patch) => {
      setGenerationLogs((prev) => {
        let found = false
        const next = prev.map((entry) => {
          if (entry.id !== attemptId) return entry
          found = true
          return { ...entry, ...patch }
        })
        if (!found) {
          next.unshift({ ...baseAttempt, ...patch })
        }
        return next.slice(0, generationLogLimit)
      })
    }

    const finalizeAttempt = (patch) => {
      if (finalized) return false
      finalized = true
      if (generationWatchdogRef.current) {
        window.clearTimeout(generationWatchdogRef.current)
        generationWatchdogRef.current = null
      }
      updateAttempt({
        durationMs: Date.now() - startedAt,
        ...patch
      })
      setLoadingPlan(false)
      return true
    }

    setGenerationLogs((prev) => ([baseAttempt, ...prev].slice(0, generationLogLimit)))

    setLoadingPlan(true)
    setError('')
    setMonthlyAjaxMessage('')
    setGenerationStatus('Generation en cours...')
    if (generationWatchdogRef.current) {
      window.clearTimeout(generationWatchdogRef.current)
      generationWatchdogRef.current = null
    }
    generationWatchdogRef.current = window.setTimeout(() => {
      const done = finalizeAttempt({
        status: 'timeout',
        axiosCode: 'UI_TIMEOUT',
        httpStatus: '',
        detail: `Le frontend a depasse ${uiTimeoutLabel} sans reponse exploitable.`
      })
      if (!done) return
      setGenerationStatus('')
      setError(`Generation trop longue: la requete a depasse ${uiTimeoutLabel}. Verifiez le backend puis relancez.`)
    }, uiTimeoutMs)
    try {
      const demandCells = []
      tasks.forEach((task) => {
        bloc6DayIndexes.forEach((dayIndex) => {
          const hs = getDayHoursFromBlock2(dayIndex)
          hs.forEach((h) => {
            demandCells.push({
              task_id: task.id,
              day_of_week: dayIndex,
              hour: h,
              percent_required: getDemand(task.id, dayIndex, h),
              min_agents: getMinAgents(task.id, dayIndex, h)
            })
          })
        })
      })

      const visiblePlanningConditions = buildPlanningConditionsPayload(planningConditions)

      const payload = {
        config: {
          year: Number(year),
          month: Number(month),
          generation_timeout_seconds: computeBackendGenerationTimeoutSeconds(),
          off_days_per_week: Number(offDaysPerWeek),
          max_lunch_breaks: Number(maxLunchBreaks),
          week_start: weekStart,
          working_days: [0, 1, 2, 3, 4, 5, 6],
          day_hours: dayHours,
          shift_options: resolveShiftOptions(shiftPreset),
          peak_hours: [11, 12, 13, 16, 17, 18],
          lunch_slots: [[11, 12], [12, 13], [14, 15], [15, 16]],
          total_month_hours: Math.round(Number(totalMonthHoursToPlan)),
          daily_required_hours: monthlyHoursToPlan.slice(0, daysInSelectedMonth).map((v) => Math.round(Number(v) || 0)),
          lunch_required: true,
          planning_conditions: visiblePlanningConditions,
          exception_day: {
            day_of_week: Number(exceptionDayOfWeek),
            required_agents: Number(exceptionAgentCount),
            start: exceptionStart,
            end: exceptionEnd
          }
        },
        demand_cells: demandCells
      }

      const generatedPlan = await generatePlan(payload)
      setMonthlyGenerationResult(generatedPlan)
      setPlan(null)
      setMatrixFilterDate(null)
      saveLastPlanId(generatedPlan?.plan_id)
      savePlannerSnapshot(generatedPlan)
      finalizeAttempt({
        status: 'success',
        axiosCode: '',
        httpStatus: '200',
        detail: 'Generation terminee avec succes.',
        logLines: buildGenerationLogLines(generatedPlan)
      })
      setMonthlyAjaxMessage('Generation mensuelle terminee avec succes.')
      setGenerationStatus('Generation succes.')
    } catch (e) {
      const axiosCode = String(e?.code || e?.name || '')
      const httpStatus = e?.response?.status !== undefined ? String(e.response.status) : ''
      const axiosMessage = String(e?.message || '')
      const backendDetail = e?.response?.data?.detail
      const detailText = backendDetail
        ? (typeof backendDetail === 'string' ? backendDetail : JSON.stringify(backendDetail))
        : axiosMessage
      const formattedDetailText = formatGenerationDetail(detailText)

      const isNetworkFailure = (
        axiosCode === 'ERR_NETWORK'
        || (!httpStatus && /network\s*error/i.test(axiosMessage))
      )

      if (isNetworkFailure) {
        try {
          const history = await getHistory()
          const startedAtFloor = startedAt - (2 * 60 * 1000)
          const candidate = Array.isArray(history)
            ? history.find((item) => {
                const generatedAtMs = Date.parse(String(item?.generated_at || ''))
                return (
                  item
                  && item.plan_id
                  && Number(item.month) === Number(month)
                  && Number(item.year) === Number(year)
                  && Number.isFinite(generatedAtMs)
                  && generatedAtMs >= startedAtFloor
                )
              })
            : null

          if (candidate?.plan_id) {
            const recoveredPlan = await getPlan(candidate.plan_id)
            if (recoveredPlan?.plan_id) {
              setMonthlyGenerationResult(recoveredPlan)
              setPlan(recoveredPlan?.schedule?.length ? recoveredPlan : null)
              setMatrixFilterDate(getFirstPlanDate(recoveredPlan))
              saveLastPlanId(recoveredPlan?.plan_id)
              savePlannerSnapshot(recoveredPlan)
              finalizeAttempt({
                status: 'success',
                axiosCode: 'ERR_NETWORK_RECOVERED',
                httpStatus: '200',
                detail: 'Reponse reseau coupee, mais planning recupere depuis l\'historique.',
                logLines: buildGenerationLogLines(recoveredPlan)
              })
              setMonthlyAjaxMessage('Generation mensuelle terminee avec succes.')
              setGenerationStatus('Generation recuperee (coupure reseau contournee).')
              setError('')
              return
            }
          }
        } catch {
          // Keep default error flow when recovery is not possible.
        }
      }

      finalizeAttempt({
        status: 'error',
        axiosCode,
        httpStatus,
        detail: formattedDetailText
      })
      setGenerationStatus('')
      const detail = e?.response?.data?.detail
      if (Array.isArray(detail)) {
        setError(detail.map((x) => String(x)).join('\n'))
      } else if (detail && typeof detail === 'object') {
        setError(String(detail.message || JSON.stringify(detail)))
      } else {
        setError(formattedDetailText || detail || 'Generation planning impossible')
      }
    } finally {
      if (generationWatchdogRef.current) {
        window.clearTimeout(generationWatchdogRef.current)
        generationWatchdogRef.current = null
      }
    }
  }

  function getDailyGenerationTargetDate() {
    if (matrixFilterDate) return matrixFilterDate
    const firstWorkedRow = planningDateAgentRows.find((row) => {
      return planningTableAgentNames.some((agentName) => Number(row?.perAgent?.[agentName] || 0) > 0)
    })
    return firstWorkedRow?.date || planningDateAgentRows[0]?.date || null
  }

  function pickDailyTaskName(agentName, targetDate, dayIndex, hour, assignedByTaskHour, attemptIndex = 0) {
    const fallbackTask = sortTasksByOrder(tasks)[0]?.name || 'TRAVAIL'
    const unmetGlobalTasks = sortTasksByOrder(tasks).filter((task) => {
      const minAgents = Number(getComputedTaskMinAgents(task.id, targetDate, hour)) || 0
      const assigned = Number(assignedByTaskHour[`${hour}_${task.id}`] || 0)
      return minAgents > assigned
    })

    const allTasks = sortTasksByOrder(tasks)
    const baseCandidateTasks = unmetGlobalTasks.length
      ? [...unmetGlobalTasks, ...allTasks.filter((task) => !unmetGlobalTasks.some((candidate) => Number(candidate.id) === Number(task.id)))]
      : allTasks

    const candidateTasks = baseCandidateTasks.length
      ? [...baseCandidateTasks.slice(attemptIndex % baseCandidateTasks.length), ...baseCandidateTasks.slice(0, attemptIndex % baseCandidateTasks.length)]
      : baseCandidateTasks

    if (!candidateTasks.length) return fallbackTask

    let bestTask = candidateTasks[0]
    let bestScore = Number.NEGATIVE_INFINITY

    candidateTasks.forEach((task, index) => {
      const minAgents = Number(getComputedTaskMinAgents(task.id, targetDate, hour)) || 0
      const demandPct = Number(getDemand(task.id, dayIndex, hour)) || 0
      const assigned = Number(assignedByTaskHour[`${hour}_${task.id}`] || 0)
      const remainingMin = Math.max(0, minAgents - assigned)
      const score = (remainingMin * 1000) + (demandPct * 10) - assigned - (index * 0.001)
      if (score > bestScore) {
        bestScore = score
        bestTask = task
      }
    })

    return bestTask?.name || fallbackTask
  }

  function buildDailyScheduleEntriesFromPlanningTable(targetDate, attemptIndex = 0) {
    const planningRow = planningDateAgentRows.find((row) => String(row?.date || '') === String(targetDate || ''))
    if (!planningRow) return []

    const dayIndex = dayIndexFromDate(targetDate)
    const availableHours = getDayHoursFromBlock2(dayIndex).map((hour) => Number(hour)).filter((hour) => Number.isFinite(hour))
    if (!availableHours.length) return []

    const assignedByTaskHour = {}
    const requiredByHour = Object.fromEntries(
      availableHours.map((hour) => [hour, Math.max(0, Number(getTotalMinAgentsForDateHour(targetDate, hour)) || 0)])
    )
    const assignedCountByHour = Object.fromEntries(availableHours.map((hour) => [hour, 0]))
    const agentsToPlanBase = planningTableAgentNames
      .map((agentName) => ({
        agentName,
        plannedHours: Math.max(0, Number(planningRow?.perAgent?.[agentName] || 0))
      }))
      .filter((item) => item.plannedHours > 0)
      .sort((a, b) => b.plannedHours - a.plannedHours || a.agentName.localeCompare(b.agentName))
    const rotation = agentsToPlanBase.length ? attemptIndex % agentsToPlanBase.length : 0
    const agentsToPlan = agentsToPlanBase.length
      ? [...agentsToPlanBase.slice(rotation), ...agentsToPlanBase.slice(0, rotation)]
      : agentsToPlanBase

    const uniquePlannedHours = [...new Set(agentsToPlan.map((item) => Math.max(0, Math.round(Number(item.plannedHours) || 0))))]
    const forcedWindowByAgent = {}
    if (uniquePlannedHours.length === 1) {
      const uniformShiftLength = uniquePlannedHours[0]
      const latestStartIndex = availableHours.length - uniformShiftLength
      const shouldForceEdgeSplit = uniformShiftLength > 0 && latestStartIndex > 0 && uniformShiftLength >= availableHours.length - 3

      if (shouldForceEdgeSplit) {
        const earlyWindow = availableHours.slice(0, uniformShiftLength)
        const lateWindow = availableHours.slice(latestStartIndex, latestStartIndex + uniformShiftLength)
        const earlyCount = Math.floor(agentsToPlan.length / 2)

        agentsToPlan.forEach(({ agentName }, index) => {
          forcedWindowByAgent[agentName] = index < earlyCount ? earlyWindow : lateWindow
        })
      }
    }

    const builtEntries = []

    agentsToPlan.forEach(({ agentName, plannedHours }, agentIndex) => {
      const shiftLength = Math.max(0, Math.min(availableHours.length, Math.round(Number(plannedHours) || 0)))
      if (shiftLength <= 0) return

      const forcedWindow = Array.isArray(forcedWindowByAgent[agentName]) ? forcedWindowByAgent[agentName] : null
      if (forcedWindow?.length) {
        forcedWindow.forEach((hour) => {
          const taskName = pickDailyTaskName(agentName, targetDate, dayIndex, hour, assignedByTaskHour, attemptIndex)
          const task = tasks.find((item) => String(item?.name || '') === String(taskName || ''))
          if (task?.id !== undefined && task?.id !== null) {
            const taskHourKey = `${hour}_${task.id}`
            assignedByTaskHour[taskHourKey] = Number(assignedByTaskHour[taskHourKey] || 0) + 1
          }

          builtEntries.push({
            date: targetDate,
            hour,
            agent_name: agentName,
            task_name: taskName,
            slot_type: 'work'
          })
          assignedCountByHour[hour] = Number(assignedCountByHour[hour] || 0) + 1
        })
        return
      }

      const windowCandidates = []
      for (let startIndex = 0; startIndex <= availableHours.length - shiftLength; startIndex += 1) {
        const windowHours = availableHours.slice(startIndex, startIndex + shiftLength)
        const coveredDeficit = windowHours.reduce((sum, hour) => (
          sum + Math.max(0, Number(requiredByHour[hour] || 0) - Number(assignedCountByHour[hour] || 0))
        ), 0)
        const coveredDemand = windowHours.reduce((sum, hour) => sum + (Number(requiredByHour[hour] || 0)), 0)
        const overflowPenalty = windowHours.reduce((sum, hour) => {
          const nextCount = Number(assignedCountByHour[hour] || 0) + 1
          const required = Number(requiredByHour[hour] || 0)
          return sum + Math.max(0, nextCount - required)
        }, 0)
        windowCandidates.push({
          startIndex,
          windowHours,
          score: (coveredDeficit * 1000) + (coveredDemand * 10) - (overflowPenalty * 1000)
        })
      }

      const orderedWindows = windowCandidates.sort((a, b) => b.score - a.score || a.startIndex - b.startIndex)
      const tiedBestScore = orderedWindows[0]?.score
      const bestWindows = orderedWindows.filter((item) => item.score === tiedBestScore)
      const chosenWindow = bestWindows.length
        ? bestWindows[(attemptIndex + agentIndex) % bestWindows.length]
        : orderedWindows[0]

      ;(chosenWindow?.windowHours || []).forEach((hour) => {
        const taskName = pickDailyTaskName(agentName, targetDate, dayIndex, hour, assignedByTaskHour, attemptIndex)
        const task = tasks.find((item) => String(item?.name || '') === String(taskName || ''))
        if (task?.id !== undefined && task?.id !== null) {
          const taskHourKey = `${hour}_${task.id}`
          assignedByTaskHour[taskHourKey] = Number(assignedByTaskHour[taskHourKey] || 0) + 1
        }

        builtEntries.push({
          date: targetDate,
          hour,
          agent_name: agentName,
          task_name: taskName,
          slot_type: 'work'
        })
        assignedCountByHour[hour] = Number(assignedCountByHour[hour] || 0) + 1
      })
    })

    return builtEntries
  }

  function getCandidateTasksForAgent(agentName) {
    return sortTasksByOrder(tasks)
  }

  function getPlannedWorkHoursByAgentForDate(targetDate) {
    const planningRow = planningDateAgentRows.find((row) => String(row?.date || '') === String(targetDate || ''))
    if (!planningRow) return {}

    return planningTableAgentNames.reduce((acc, agentName) => {
      acc[agentName] = Math.max(0, Math.round(Number(planningRow?.perAgent?.[agentName] || 0)))
      return acc
    }, {})
  }

  function reassignDailyTasksForDate(scheduleEntries, targetDate) {
    const dateValue = String(targetDate || '')
    if (!dateValue) return scheduleEntries

    const dayIndex = dayIndexFromDate(dateValue)
    const nextEntries = Array.isArray(scheduleEntries)
      ? scheduleEntries.map((entry) => ({ ...entry }))
      : []
    const workEntriesByHour = new Map()

    nextEntries.forEach((entry, index) => {
      if (String(entry?.slot_type || '') !== 'work') return
      if (String(entry?.date || '') !== dateValue) return
      const hour = Number(entry?.hour)
      if (!Number.isFinite(hour)) return
      if (!workEntriesByHour.has(hour)) workEntriesByHour.set(hour, [])
      workEntriesByHour.get(hour).push({ index, entry: nextEntries[index] })
    })

    Array.from(workEntriesByHour.keys()).sort((a, b) => a - b).forEach((hour) => {
      const slots = workEntriesByHour.get(hour) || []
      const assignedTaskIds = {}
      const assignedSlotIndexes = new Set()
      const agentOptionsBySlotIndex = new Map(
        slots.map((slot) => {
          return [slot.index, sortTasksByOrder(tasks)]
        })
      )

      const sortedTasks = sortTasksByOrder(tasks).map((task, index) => ({
        task,
        index,
        minAgents: Number(getComputedTaskMinAgents(task.id, dateValue, hour)) || 0,
        demandPct: Number(getDemand(task.id, dayIndex, hour)) || 0
      }))

      sortedTasks
        .sort((a, b) => b.minAgents - a.minAgents || b.demandPct - a.demandPct || a.index - b.index)
        .forEach(({ task }) => {
          const targetCount = Number(getComputedTaskMinAgents(task.id, dateValue, hour)) || 0
          if (targetCount <= 0) return

          const eligibleSlots = slots
            .filter((slot) => !assignedSlotIndexes.has(slot.index))
            .map((slot) => ({
              ...slot,
              candidateTasks: agentOptionsBySlotIndex.get(slot.index) || []
            }))
            .filter((slot) => slot.candidateTasks.some((candidate) => Number(candidate.id) === Number(task.id)))
            .sort((a, b) => {
              const aOptions = (a.candidateTasks || []).length
              const bOptions = (b.candidateTasks || []).length
              return aOptions - bOptions || String(a.entry.agent_name || '').localeCompare(String(b.entry.agent_name || ''))
            })

          const alreadyAssigned = Number(assignedTaskIds[task.id] || 0)
          const missing = Math.max(0, targetCount - alreadyAssigned)
          eligibleSlots.slice(0, missing).forEach((slot) => {
            nextEntries[slot.index] = {
              ...nextEntries[slot.index],
              task_name: task.name
            }
            assignedTaskIds[task.id] = Number(assignedTaskIds[task.id] || 0) + 1
            assignedSlotIndexes.add(slot.index)
          })
        })

      slots
        .filter((slot) => !assignedSlotIndexes.has(slot.index))
        .forEach((slot) => {
          const candidateTasks = agentOptionsBySlotIndex.get(slot.index) || []
          const fallbackTask = candidateTasks[0] || sortTasksByOrder(tasks)[0] || null
          if (!fallbackTask) return

          let bestTask = fallbackTask
          let bestScore = Number.NEGATIVE_INFINITY
          candidateTasks.forEach((task, index) => {
            const demandPct = Number(getDemand(task.id, dayIndex, hour)) || 0
            const assigned = Number(assignedTaskIds[task.id] || 0)
            const targetMin = Number(getComputedTaskMinAgents(task.id, dateValue, hour)) || 0
            const score = (Math.max(0, targetMin - assigned) * 1000) + (demandPct * 10) - assigned - (index * 0.001)
            if (score > bestScore) {
              bestScore = score
              bestTask = task
            }
          })

          nextEntries[slot.index] = {
            ...nextEntries[slot.index],
            task_name: bestTask.name
          }
          assignedTaskIds[bestTask.id] = Number(assignedTaskIds[bestTask.id] || 0) + 1
          assignedSlotIndexes.add(slot.index)
        })
    })

    return nextEntries
  }

  function reassignDailyTasksFromSchedule(scheduleEntries) {
    const entries = Array.isArray(scheduleEntries) ? scheduleEntries : []
    const dateKeys = Array.from(new Set(entries.map((entry) => String(entry?.date || '')).filter(Boolean))).sort()
    return dateKeys.reduce((acc, dateValue) => reassignDailyTasksForDate(acc, dateValue), entries)
  }

  function rebalanceDailyCoverageForDate(scheduleEntries, targetDate) {
    const dateValue = String(targetDate || '')
    if (!dateValue) return scheduleEntries

    const nextEntries = Array.isArray(scheduleEntries)
      ? scheduleEntries.map((entry) => ({ ...entry }))
      : []
    const bucketEntriesMap = new Map()
    const workCountByBucket = {}
    const dayIndex = dayIndexFromDate(dateValue)
    const requiredByBucket = {}

    nextEntries.forEach((entry, index) => {
      if (String(entry?.date || '') !== dateValue) return
      if (String(entry?.slot_type || '') !== 'work') return
      const bucket = normalizeHourBucket(entry?.hour)
      if (!Number.isFinite(bucket)) return
      if (!bucketEntriesMap.has(bucket)) bucketEntriesMap.set(bucket, [])
      bucketEntriesMap.get(bucket).push({ index, entry: nextEntries[index] })
      workCountByBucket[bucket] = Number(workCountByBucket[bucket] || 0) + 1
    })

    getDayHoursFromBlock2(dayIndex).forEach((hour) => {
      const bucket = Number(hour)
      if (!Number.isFinite(bucket)) return
      requiredByBucket[bucket] = Number(getTotalMinAgentsForDateHour(dateValue, bucket)) || 0
      if (workCountByBucket[bucket] === undefined) workCountByBucket[bucket] = 0
      if (!bucketEntriesMap.has(bucket)) bucketEntriesMap.set(bucket, [])
    })

    const getSurplusBuckets = () => Object.keys(requiredByBucket)
      .map((key) => Number(key))
      .filter((bucket) => Number(workCountByBucket[bucket] || 0) > Number(requiredByBucket[bucket] || 0))
      .sort((a, b) => {
        const surplusDiff = (Number(workCountByBucket[b] || 0) - Number(requiredByBucket[b] || 0)) - (Number(workCountByBucket[a] || 0) - Number(requiredByBucket[a] || 0))
        if (surplusDiff !== 0) return surplusDiff
        return a - b
      })

    const deficitBuckets = Object.keys(requiredByBucket)
      .map((key) => Number(key))
      .filter((bucket) => Number(workCountByBucket[bucket] || 0) < Number(requiredByBucket[bucket] || 0))
      .sort((a, b) => a - b)

    deficitBuckets.forEach((targetBucket) => {
      let missing = Math.max(0, Number(requiredByBucket[targetBucket] || 0) - Number(workCountByBucket[targetBucket] || 0))
      while (missing > 0) {
        const sourceBucket = getSurplusBuckets().find((bucket) => bucket !== targetBucket)
        if (!Number.isFinite(sourceBucket)) break

        const sourceEntries = bucketEntriesMap.get(sourceBucket) || []
        const movableSlotIndex = sourceEntries.findIndex(({ entry }) => {
          const agentName = String(entry?.agent_name || '')
          if (!agentName) return false
          return !nextEntries.some((candidate, candidateIndex) => {
            if (candidateIndex === undefined) return false
            if (String(candidate?.date || '') !== dateValue) return false
            if (String(candidate?.agent_name || '') !== agentName) return false
            return normalizeHourBucket(candidate?.hour) === targetBucket
          })
        })

        if (movableSlotIndex < 0) break

        const movableSlot = sourceEntries[movableSlotIndex]
        nextEntries[movableSlot.index] = {
          ...nextEntries[movableSlot.index],
          hour: toScheduleHourValue(targetBucket, nextEntries[movableSlot.index]?.hour)
        }

        sourceEntries.splice(movableSlotIndex, 1)
        bucketEntriesMap.set(sourceBucket, sourceEntries)

        const targetEntries = bucketEntriesMap.get(targetBucket) || []
        targetEntries.push({ index: movableSlot.index, entry: nextEntries[movableSlot.index] })
        bucketEntriesMap.set(targetBucket, targetEntries)

        workCountByBucket[sourceBucket] = Math.max(0, Number(workCountByBucket[sourceBucket] || 0) - 1)
        workCountByBucket[targetBucket] = Number(workCountByBucket[targetBucket] || 0) + 1
        missing -= 1
      }
    })

    return nextEntries
  }

  function rebalanceDailyCoverageFromSchedule(scheduleEntries) {
    const entries = Array.isArray(scheduleEntries) ? scheduleEntries : []
    const dateKeys = Array.from(new Set(entries.map((entry) => String(entry?.date || '')).filter(Boolean))).sort()
    return dateKeys.reduce((acc, dateValue) => rebalanceDailyCoverageForDate(acc, dateValue), entries)
  }

  function trimDailySurplusForDate(scheduleEntries, targetDate) {
    const dateValue = String(targetDate || '')
    if (!dateValue) return scheduleEntries

    const nextEntries = Array.isArray(scheduleEntries)
      ? scheduleEntries.map((entry) => ({ ...entry }))
      : []
    const plannedHoursByAgent = getPlannedWorkHoursByAgentForDate(dateValue)

    const buildBucketState = () => {
      const bucketEntriesMap = new Map()
      const workCountByBucket = {}
      const workCountByAgent = {}
      nextEntries.forEach((entry, index) => {
        if (String(entry?.date || '') !== dateValue) return
        if (String(entry?.slot_type || '') !== 'work') return
        const bucket = normalizeHourBucket(entry?.hour)
        const agentName = String(entry?.agent_name || '')
        if (!Number.isFinite(bucket) || !agentName) return
        if (!bucketEntriesMap.has(bucket)) bucketEntriesMap.set(bucket, [])
        bucketEntriesMap.get(bucket).push({ index, entry: nextEntries[index] })
        workCountByBucket[bucket] = Number(workCountByBucket[bucket] || 0) + 1
        workCountByAgent[agentName] = Number(workCountByAgent[agentName] || 0) + 1
      })
      return { bucketEntriesMap, workCountByBucket, workCountByAgent }
    }

    const dayIndex = dayIndexFromDate(dateValue)
    const requiredByBucket = {}
    getDayHoursFromBlock2(dayIndex).forEach((hour) => {
      const bucket = Number(hour)
      if (!Number.isFinite(bucket)) return
      requiredByBucket[bucket] = Number(getTotalMinAgentsForDateHour(dateValue, bucket)) || 0
    })

    let state = buildBucketState()
    const surplusBuckets = Object.keys(requiredByBucket)
      .map((key) => Number(key))
      .filter((bucket) => Number(state.workCountByBucket[bucket] || 0) > Number(requiredByBucket[bucket] || 0))
      .sort((a, b) => a - b)

    surplusBuckets.forEach((bucket) => {
      let extra = Math.max(0, Number(state.workCountByBucket[bucket] || 0) - Number(requiredByBucket[bucket] || 0))
      while (extra > 0) {
        const bucketEntries = (state.bucketEntriesMap.get(bucket) || [])
          .filter(({ entry }) => {
            const agentName = String(entry?.agent_name || '')
            const currentHours = Number(state.workCountByAgent[agentName] || 0)
            const plannedHours = Number(plannedHoursByAgent[agentName] || 0)
            return currentHours > plannedHours
          })
          .filter(({ index }) => nextEntries[index] !== null)
          .sort((a, b) => {
            const aAgent = String(a.entry?.agent_name || '')
            const bAgent = String(b.entry?.agent_name || '')
            const aHours = Number(state.workCountByAgent[aAgent] || 0)
            const bHours = Number(state.workCountByAgent[bAgent] || 0)
            return bHours - aHours || aAgent.localeCompare(bAgent)
          })

        const removable = bucketEntries[0]
        if (!removable) break

        const agentName = String(removable.entry?.agent_name || '')
        nextEntries[removable.index] = null
        state.workCountByBucket[bucket] = Math.max(0, Number(state.workCountByBucket[bucket] || 0) - 1)
        state.workCountByAgent[agentName] = Math.max(0, Number(state.workCountByAgent[agentName] || 0) - 1)
        extra -= 1
      }
    })

    return nextEntries.filter(Boolean)
  }

  function trimDailySurplusFromSchedule(scheduleEntries) {
    const entries = Array.isArray(scheduleEntries) ? scheduleEntries : []
    const dateKeys = Array.from(new Set(entries.map((entry) => String(entry?.date || '')).filter(Boolean))).sort()
    return dateKeys.reduce((acc, dateValue) => trimDailySurplusForDate(acc, dateValue), entries)
  }

  async function handleGenerateDailyPlan() {
    if (loadingPlan) return
    const uiTimeoutMs = getGenerationUiTimeoutMs('daily')
    const uiTimeoutLabel = getGenerationUiTimeoutLabel('daily')
    if (!monthlyGenerationResult?.plan_id) {
      setError('Generation journaliere impossible: aucun planning mensuel disponible.')
      return
    }

    if (!planningDateAgentRows?.length) {
      setError('Generation journaliere impossible: aucun jour disponible dans le tableau Planning Date / Agent.')
      return
    }

    const startedAt = Date.now()
    const attemptId = `${startedAt}_${Math.random().toString(36).slice(2, 8)}`
    let finalized = false
    const baseAttempt = {
      id: attemptId,
      scope: 'daily',
      clickedAtMs: startedAt,
      durationMs: null,
      status: 'pending',
      axiosCode: '',
      httpStatus: '',
      detail: '',
      logLines: []
    }

    const updateAttempt = (patch) => {
      setGenerationLogs((prev) => {
        let found = false
        const next = prev.map((entry) => {
          if (entry.id !== attemptId) return entry
          found = true
          return { ...entry, ...patch }
        })
        if (!found) {
          next.unshift({ ...baseAttempt, ...patch })
        }
        return next.slice(0, generationLogLimit)
      })
    }

    const finalizeAttempt = (patch) => {
      if (finalized) return false
      finalized = true
      if (generationWatchdogRef.current) {
        window.clearTimeout(generationWatchdogRef.current)
        generationWatchdogRef.current = null
      }
      updateAttempt({
        durationMs: Date.now() - startedAt,
        ...patch
      })
      setLoadingPlan(false)
      return true
    }

    setGenerationLogs((prev) => ([baseAttempt, ...prev].slice(0, generationLogLimit)))

    setLoadingPlan(true)
    setError('')
    setGenerationStatus('Generation journaliere en cours pour tous les jours...')
    if (generationWatchdogRef.current) {
      window.clearTimeout(generationWatchdogRef.current)
      generationWatchdogRef.current = null
    }
    generationWatchdogRef.current = window.setTimeout(() => {
      const done = finalizeAttempt({
        status: 'timeout',
        axiosCode: 'UI_TIMEOUT',
        httpStatus: '',
        detail: `Le frontend a depasse ${uiTimeoutLabel} sans reponse exploitable.`
      })
      if (!done) return
      setGenerationStatus('')
      setError(`Generation trop longue: la requete a depasse ${uiTimeoutLabel}. Verifiez le backend puis relancez.`)
    }, uiTimeoutMs)

    try {
      let bestPlan = null
      let bestCoverage = null

      for (let attemptIndex = 0; attemptIndex < DAILY_GENERATION_MAX_ATTEMPTS; attemptIndex += 1) {
        setGenerationStatus(`Generation journaliere tentative ${attemptIndex + 1}/${DAILY_GENERATION_MAX_ATTEMPTS}...`)

        const allNextEntries = []
        planningDateAgentRows.forEach((row) => {
          const dayEntries = buildDailyScheduleEntriesFromPlanningTable(row.date, attemptIndex)
          allNextEntries.push(...dayEntries)
        })

        if (!allNextEntries.length) {
          finalizeAttempt({
            status: 'error',
            axiosCode: '',
            httpStatus: '',
            detail: 'Aucune entree generee depuis la table Planning Date / Agent.'
          })
          setGenerationStatus('')
          setError('Aucune entree generee depuis la table Planning Date / Agent.')
          return
        }

        await bulkReplaceScheduleEntries(monthlyGenerationResult.plan_id, allNextEntries)
        setGenerationStatus(`Reallocation tentative ${attemptIndex + 1}/${DAILY_GENERATION_MAX_ATTEMPTS} selon Planning mensuel + Bloc 6...`)
        const refreshedPlan = await getPlan(monthlyGenerationResult.plan_id)
        const retaskedScheduleEntries = reassignDailyTasksFromSchedule(refreshedPlan?.schedule || [])
        const rebalancedScheduleEntries = rebalanceDailyCoverageFromSchedule(retaskedScheduleEntries)
        const trimmedScheduleEntries = trimDailySurplusFromSchedule(rebalancedScheduleEntries)
        const finalizedCandidateEntries = reassignDailyTasksFromSchedule(trimmedScheduleEntries)
        await bulkReplaceScheduleEntries(monthlyGenerationResult.plan_id, finalizedCandidateEntries)

        setGenerationStatus(`Insertion pauses tentative ${attemptIndex + 1}/${DAILY_GENERATION_MAX_ATTEMPTS} selon C6...`)
        await postprocessDailyPlan(monthlyGenerationResult.plan_id)

        const postprocessedPlan = await getPlan(monthlyGenerationResult.plan_id)
        const retaskedPostprocessedEntries = reassignDailyTasksFromSchedule(postprocessedPlan?.schedule || [])
        const rebalancedPostprocessedEntries = rebalanceDailyCoverageFromSchedule(retaskedPostprocessedEntries)
        const trimmedPostprocessedEntries = trimDailySurplusFromSchedule(rebalancedPostprocessedEntries)
        const finalizedEntriesWithBreaks = reassignDailyTasksFromSchedule(trimmedPostprocessedEntries)
        await bulkReplaceScheduleEntries(monthlyGenerationResult.plan_id, finalizedEntriesWithBreaks)

        const finalizedPlan = await getPlan(monthlyGenerationResult.plan_id)
        const coverageCheck = evaluateDailyCoverageAgainstBloc6(finalizedPlan?.schedule || [])

        if (!bestCoverage || coverageCheck.totalShortage < bestCoverage.totalShortage) {
          bestCoverage = coverageCheck
          bestPlan = finalizedPlan
        }

        if ((Date.now() - startedAt) >= DAILY_GENERATION_BEST_EFFORT_MS && bestPlan) {
          setPlan(bestPlan)
          setMonthlyGenerationResult(bestPlan)
          saveLastPlanId(bestPlan?.plan_id)
          savePlannerSnapshot(bestPlan)
          setMatrixFilterDate(planningDateAgentRows[0]?.date || null)
          finalizeAttempt({
            status: 'best-effort',
            axiosCode: 'BEST_EFFORT',
            httpStatus: '200',
            detail: `Best effort affiche apres ${DAILY_GENERATION_BEST_EFFORT_LABEL}. ${bestCoverage?.violations?.slice(0, 8).join(' | ') || 'Couverture partielle conservee.'}`,
            logLines: []
          })
          setGenerationStatus(`Planning journalier best effort affiche apres ${DAILY_GENERATION_BEST_EFFORT_LABEL}.`)
          setError('')
          return
        }

        if (coverageCheck.isStrictlySatisfied) {
          setPlan(finalizedPlan)
          setMonthlyGenerationResult(finalizedPlan)
          saveLastPlanId(finalizedPlan?.plan_id)
          savePlannerSnapshot(finalizedPlan)
          setMatrixFilterDate(planningDateAgentRows[0]?.date || null)
          finalizeAttempt({
            status: 'success',
            axiosCode: '',
            httpStatus: '200',
            detail: `Planning journalier genere avec succes avec egalite stricte entre Total agent/Heure et Total agent requis/Heure apres ${attemptIndex + 1} tentative(s).`,
            logLines: []
          })
          setGenerationStatus('Planning journalier genere pour tous les jours.')
          return
        }
      }

      if (bestPlan) {
        setPlan(bestPlan)
        setMonthlyGenerationResult(bestPlan)
        saveLastPlanId(bestPlan?.plan_id)
        savePlannerSnapshot(bestPlan)
        setMatrixFilterDate(planningDateAgentRows[0]?.date || null)
      }

      const shortageDetail = bestCoverage?.violations?.slice(0, 8).join(' | ') || 'Couverture Bloc 6 insuffisante.'
      finalizeAttempt({
        status: 'error',
        axiosCode: 'STRICT_RETRY_FAILED',
        httpStatus: '200',
        detail: `Echec apres ${DAILY_GENERATION_MAX_ATTEMPTS} tentatives. ${shortageDetail}`,
        logLines: []
      })
      setGenerationStatus('')
      setError(`Generation journaliere inachevee: egalite stricte entre Total agent/Heure et Total agent requis/Heure non respectee apres ${DAILY_GENERATION_MAX_ATTEMPTS} tentatives. ${shortageDetail}`)
      return
    } catch (e) {
      const httpStatus = e?.response?.status !== undefined ? String(e.response.status) : ''
      const detail = e?.response?.data?.detail
      const detailText = Array.isArray(detail)
        ? detail.map((x) => String(x)).join('\n')
        : (detail && typeof detail === 'object')
          ? String(detail.message || JSON.stringify(detail))
          : String(detail || e?.message || 'Generation journaliere impossible')
      finalizeAttempt({
        status: 'error',
        axiosCode: String(e?.code || e?.name || ''),
        httpStatus,
        detail: detailText
      })
      setGenerationStatus('')
      setError(detailText || 'Generation journaliere impossible')
    } finally {
      if (generationWatchdogRef.current) {
        window.clearTimeout(generationWatchdogRef.current)
        generationWatchdogRef.current = null
      }
    }
  }

  async function handleCellEdit(slot) {
    if (!plan?.plan_id || !slot?.id) return
    const nextTask = window.prompt('Nouvelle tache (laisser vide pour annuler):', slot.task_name)
    if (!nextTask || nextTask === slot.task_name) return
    try {
      await updateScheduleEntry(plan.plan_id, slot.id, { task_name: nextTask })
      setPlan((prev) => {
        if (!prev) return prev
        return {
          ...prev,
          schedule: prev.schedule.map((s) => (s.id === slot.id ? { ...s, task_name: nextTask } : s))
        }
      })
    } catch (e) {
      setError(e?.response?.data?.detail || 'Modification manuelle impossible')
    }
  }

  async function handleAbsence() {
    if (!plan?.plan_id || !absenceAgent || !absenceDate) return
    try {
      const result = await declareAbsence(plan.plan_id, { agent_name: absenceAgent, date: absenceDate })
      const refreshed = await getPlan(plan.plan_id)
      setPlan(refreshed)
      setError(`Remplacements effectues: ${result.replaced}. ${result.alerts.join(' | ')}`)
    } catch (e) {
      setError(e?.response?.data?.detail || 'Traitement absence impossible')
    }
  }

  function dayIndexFromDate(dateStr) {
    const jsDay = new Date(`${dateStr}T00:00:00`).getDay()
    return (jsDay + 6) % 7
  }

  function requiredForDateHour(dateStr, hour) {
    const dayIndex = dayIndexFromDate(dateStr)
    const slotKey = Number(hour)
    const isExceptionDay = Number(exceptionAgentCount) > 0 && dayIndex === Number(exceptionDayOfWeek)
    const dayStart = isExceptionDay ? timeValueToHour(exceptionStart) : Number(dayHours[dayIndex]?.start ?? 8)
    const dayEnd = isExceptionDay ? timeValueToHour(exceptionEnd) : Number(dayHours[dayIndex]?.end ?? 20)
    const isStartSlot = slotKey === dayStart
    const isEndSlot = slotKey === dayEnd - 1
    const explicitHourDemand = tasks.some((task) => {
      const key = `${task.id}_${dayIndex}_${slotKey}`
      return demandMap[key] !== undefined
    })
    const receptionTask = tasks
      .filter((t) => normalizeTaskName(t?.name).includes('reception'))
      .sort((a, b) => Number(a.id) - Number(b.id))[0]
    let required = 0
    tasks.forEach((task) => {
      const pct = getDemand(task.id, dayIndex, slotKey)
      let needed = Math.max(0, Math.round((pct / 100) * Math.max(agents.length, 1)))
      if (!explicitHourDemand) {
        if (isStartSlot) needed = Math.max(needed, Number(task.min_start_agents || 0))
        if (isEndSlot) needed = Math.max(needed, Number(task.min_end_agents || 0))
        if ([11, 12, 13, 16, 17, 18].includes(slotKey)) {
          needed = Math.max(needed, needed > 0 ? needed + 1 : 1)
        }
      }

      needed = Math.max(needed, fixedWindowRequired(task, slotKey))
      needed = Math.max(needed, getComputedTaskMinAgents(task.id, dateStr, slotKey))

      if (receptionTask && Number(task.id) === Number(receptionTask.id)) {
        needed += astreinteCarryToReception(tasks, slotKey)
      }

      required += needed
    })
    return required
  }

  async function handleDropOnCell(targetMeta, sourceEntryIdParam) {
    const sourceEntryId = sourceEntryIdParam ?? dragEntryId
    if (!plan?.plan_id || !sourceEntryId) return

    const sourceEntry = plan.schedule.find((s) => Number(s.id) === Number(sourceEntryId))
    if (!sourceEntry) return

    const targetEntryId = targetMeta?.targetEntryId ? Number(targetMeta.targetEntryId) : null
    const targetSlotsCount = Number(targetMeta?.targetSlotsCount || 0)
    const targetAgentName = targetMeta?.agent_name
    const targetDate = targetMeta?.date
    const targetHour = Number(targetMeta?.hour)

    if (!targetAgentName || !targetDate || Number.isNaN(targetHour)) return

    if (
      sourceEntry.agent_name === targetAgentName &&
      sourceEntry.date === targetDate &&
      Number(sourceEntry.hour) === targetHour
    ) {
      return
    }

    const sourceSlotsCount = plan.schedule.filter(
      (s) => s.agent_name === sourceEntry.agent_name && s.date === sourceEntry.date && Number(s.hour) === Number(sourceEntry.hour)
    ).length
    if (sourceSlotsCount > 1 || targetSlotsCount > 1) {
      setError('Action refusee: un agent doit avoir une seule tache par heure.')
      return
    }

    try {
      if (targetEntryId && Number(targetEntryId) !== Number(sourceEntryId)) {
        const result = await swapScheduleEntries(plan.plan_id, {
          source_entry_id: Number(sourceEntryId),
          target_entry_id: Number(targetEntryId)
        })
        setPlan((prev) => {
          if (!prev) return prev
          return {
            ...prev,
            schedule: prev.schedule.map((s) => {
              if (s.id === result.source.id) {
                return { ...s, ...result.source }
              }
              if (s.id === result.target.id) {
                return { ...s, ...result.target }
              }
              return s
            })
          }
        })
      } else {
        const updated = await updateScheduleEntry(plan.plan_id, Number(sourceEntryId), {
          agent_name: targetAgentName,
          date: targetDate,
          hour: targetHour
        })
        setPlan((prev) => {
          if (!prev) return prev
          return {
            ...prev,
            schedule: prev.schedule.map((s) => (s.id === updated.id ? { ...s, ...updated } : s))
          }
        })
      }
    } catch (e) {
      setError(e?.response?.data?.detail || 'Drag and drop impossible')
    } finally {
      setDragEntryId(null)
    }
  }

  function handleCopyFromCell(cellSlots) {
    if (!Array.isArray(cellSlots) || cellSlots.length !== 1) {
      setError('Copie impossible: la cellule doit contenir une seule tache/pause.')
      return
    }
    const slot = cellSlots[0]
    setCopiedSlotData({
      source_entry_id: slot.id,
      task_name: slot.task_name,
      slot_type: slot.slot_type,
      label: slot.slot_type === 'break' ? 'PAUSE' : slot.task_name
    })
    setError('')
  }

  async function handlePasteToCell(cellSlots, targetAgent, targetDate, targetHour) {
    if (!plan?.plan_id || !copiedSlotData) return
    if (!Array.isArray(cellSlots)) {
      setError('Collage impossible: cellule cible invalide.')
      return
    }

    if (cellSlots.length > 1) {
      setError('Collage impossible: la cellule cible est en conflit (plusieurs entrees).')
      return
    }

    try {
      const copiedTaskName = copiedSlotData.slot_type === 'break' ? 'PAUSE' : copiedSlotData.task_name
      if (cellSlots.length === 1 && cellSlots[0]?.id) {
        const targetSlot = cellSlots[0]
        const updated = await updateScheduleEntry(plan.plan_id, Number(targetSlot.id), {
          task_name: copiedTaskName,
          slot_type: copiedSlotData.slot_type
        })
        setPlan((prev) => {
          if (!prev) return prev
          return {
            ...prev,
            schedule: prev.schedule.map((s) => (s.id === updated.id ? { ...s, ...updated } : s))
          }
        })
      } else {
        const created = await createScheduleEntry(plan.plan_id, {
          agent_name: targetAgent,
          date: targetDate,
          hour: Number(targetHour),
          task_name: copiedTaskName,
          slot_type: copiedSlotData.slot_type
        })
        setPlan((prev) => {
          if (!prev) return prev
          return {
            ...prev,
            schedule: [...prev.schedule, created]
          }
        })
      }

      setError('')
    } catch (e) {
      setError(e?.response?.data?.detail || 'Collage impossible')
    }
  }

  async function handleDeleteCell(cellSlots) {
    if (!plan?.plan_id) return
    if (!Array.isArray(cellSlots) || cellSlots.length === 0) {
      setError('Suppression impossible: cellule vide.')
      return
    }

    const idsToDelete = cellSlots
      .map((slot) => Number(slot?.id))
      .filter((id) => Number.isFinite(id) && id > 0)

    if (!idsToDelete.length) {
      setError('Suppression impossible: entree invalide.')
      return
    }

    const confirmed = window.confirm(
      idsToDelete.length > 1
        ? `Supprimer ${idsToDelete.length} entrees dans cette cellule ?`
        : 'Supprimer cette cellule ?'
    )
    if (!confirmed) return

    try {
      await Promise.all(idsToDelete.map((entryId) => deleteScheduleEntry(plan.plan_id, entryId)))
      const refreshedPlan = await getPlan(plan.plan_id)
      const retaskedScheduleEntries = reassignDailyTasksFromSchedule(refreshedPlan?.schedule || [])
      const rebalancedScheduleEntries = rebalanceDailyCoverageFromSchedule(retaskedScheduleEntries)
      const trimmedScheduleEntries = trimDailySurplusFromSchedule(rebalancedScheduleEntries)
      const finalizedEntries = reassignDailyTasksFromSchedule(trimmedScheduleEntries)
      await bulkReplaceScheduleEntries(plan.plan_id, finalizedEntries)
      const finalPlan = await getPlan(plan.plan_id)
      setPlan(finalPlan)
      savePlannerSnapshot(finalPlan)
      setError('')
    } catch (e) {
      setError(e?.response?.data?.detail || 'Suppression cellule impossible')
    }
  }

  async function handleSwapOffWithWorkingAgent(offAgentName, targetDate) {
    if (!plan?.plan_id || !offAgentName || !targetDate) return

    const workByAgent = {}
    ;(plan.schedule || []).forEach((slot) => {
      if (slot?.slot_type !== 'work') return
      if (String(slot?.date) !== String(targetDate)) return
      const name = String(slot?.agent_name || '')
      if (!name || name === offAgentName) return
      if (!workByAgent[name]) workByAgent[name] = []
      workByAgent[name].push(slot)
    })

    const workingAgents = Object.keys(workByAgent).sort()
    if (!workingAgents.length) {
      setError('Permutation impossible: aucun agent en travail sur cette date.')
      return
    }

    const pickedRaw = window.prompt(
      `Agent en travail pour permutation (${targetDate}) :\n${workingAgents.join(', ')}`,
      workingAgents[0]
    )
    if (!pickedRaw) return

    const picked = workingAgents.find((name) => name.toLowerCase() === String(pickedRaw).trim().toLowerCase())
    if (!picked) {
      setError('Permutation annulee: agent selectionne introuvable.')
      return
    }

    const sourceSlots = (workByAgent[picked] || []).sort((a, b) => Number(a.hour) - Number(b.hour))
    if (!sourceSlots.length) {
      setError('Permutation impossible: aucun slot de travail a permuter.')
      return
    }

    try {
      for (const slot of sourceSlots) {
        await updateScheduleEntry(plan.plan_id, Number(slot.id), {
          agent_name: offAgentName
        })
      }
      const refreshed = await getPlan(plan.plan_id)
      setPlan(refreshed)
      setError('')
    } catch (e) {
      setError(e?.response?.data?.detail || 'Permutation OFF -> Travail impossible')
    }
  }

  async function handleActivateOffAsWork(offAgentName, targetDate) {
    if (!plan?.plan_id || !offAgentName || !targetDate) return

    const workByAgent = {}
    ;(plan.schedule || []).forEach((slot) => {
      if (slot?.slot_type !== 'work') return
      if (String(slot?.date) !== String(targetDate)) return
      const name = String(slot?.agent_name || '')
      if (!name || name === offAgentName) return
      if (!workByAgent[name]) workByAgent[name] = []
      workByAgent[name].push(slot)
    })

    const workingAgents = Object.keys(workByAgent).sort()
    if (!workingAgents.length) {
      setError('Activation impossible: aucun agent en travail a copier sur cette date.')
      return
    }

    const pickedRaw = window.prompt(
      `Activer OFF en travail (${targetDate}).\nChoisir l'agent modele :\n${workingAgents.join(', ')}`,
      workingAgents[0]
    )
    if (!pickedRaw) return

    const picked = workingAgents.find((name) => name.toLowerCase() === String(pickedRaw).trim().toLowerCase())
    if (!picked) {
      setError('Activation annulee: agent modele introuvable.')
      return
    }

    const templateSlots = (workByAgent[picked] || []).sort((a, b) => Number(a.hour) - Number(b.hour))
    if (!templateSlots.length) {
      setError('Activation impossible: aucun slot modele trouve.')
      return
    }

    try {
      for (const slot of templateSlots) {
        await createScheduleEntry(plan.plan_id, {
          agent_name: offAgentName,
          date: targetDate,
          hour: Number(slot.hour),
          task_name: String(slot.task_name || 'TRAVAIL'),
          slot_type: 'work'
        })
      }
      const refreshed = await getPlan(plan.plan_id)
      setPlan(refreshed)
      setError('')
    } catch (e) {
      setError(e?.response?.data?.detail || 'Activation OFF -> Travail impossible')
    }
  }

  function buildSummaryFromPlanningRows(rows, sourceSummary, orderedAgentNames) {
    const targetHoursByAgent = {}
    ;(sourceSummary || []).forEach((item) => {
      const canonicalName = canonicalPlanningAgentName(item?.agent_name)
      if (!canonicalName) return
      targetHoursByAgent[canonicalName] = Number(targetHoursByAgent[canonicalName] || 0) + (Number(item?.target_hours) || 0)
    })

    const assignedHoursByAgent = {}
    ;(rows || []).forEach((row) => {
      const sourcePerAgent = row?.per_agent && typeof row.per_agent === 'object'
        ? row.per_agent
        : (row?.perAgent && typeof row.perAgent === 'object' ? row.perAgent : {})
      const perAgent = buildCanonicalPerAgentMap(sourcePerAgent)
      Object.entries(perAgent).forEach(([agentName, hours]) => {
        assignedHoursByAgent[agentName] = Number(assignedHoursByAgent[agentName] || 0) + (Number(hours) || 0)
      })
    })

    const orderedNames = []
    const seen = new Set()
    const appendName = (name) => {
      const canonicalName = canonicalPlanningAgentName(name)
      if (!canonicalName || seen.has(canonicalName)) return
      seen.add(canonicalName)
      orderedNames.push(canonicalName)
    }

    ;(orderedAgentNames || []).forEach((name) => appendName(name))
    Object.keys(targetHoursByAgent).forEach((name) => appendName(name))
    Object.keys(assignedHoursByAgent).forEach((name) => appendName(name))

    return orderedNames.map((agentName) => ({
      agent_name: agentName,
      assigned_hours: Number(assignedHoursByAgent[agentName] || 0),
      target_hours: Number(targetHoursByAgent[agentName] || 0)
    }))
  }

  function updatePlanningTableCellHours(agentName, targetDate, nextHours) {
    const canonicalAgentName = canonicalPlanningAgentName(agentName)
    const normalizedHours = Math.max(0, Math.round(Number(nextHours) || 0))
    const sourceRows = Array.isArray(monthlyGenerationResult?.planning_rows)
      ? monthlyGenerationResult.planning_rows
      : (Array.isArray(plan?.planning_rows) ? plan.planning_rows : [])

    if (!canonicalAgentName || !targetDate || !sourceRows.length) {
      setError('Modification impossible: aucune ligne Planning Date / Agent disponible.')
      return false
    }

    let updated = false
    const updatedRows = sourceRows.map((row) => {
      if (String(row?.date || '') !== String(targetDate || '')) return row
      updated = true

      const sourcePerAgent = row?.per_agent && typeof row.per_agent === 'object'
        ? row.per_agent
        : (row?.perAgent && typeof row.perAgent === 'object' ? row.perAgent : {})
      const perAgent = buildCanonicalPerAgentMap(sourcePerAgent)
      perAgent[canonicalAgentName] = normalizedHours

      const generatedTotal = Object.values(perAgent).reduce((acc, value) => acc + (Number(value) || 0), 0)
      const activeAgents = Object.values(perAgent).filter((value) => (Number(value) || 0) > 0).length

      return {
        ...row,
        per_agent: perAgent,
        perAgent: perAgent,
        generated_total: generatedTotal,
        generatedTotal,
        active_agents: activeAgents,
        activeAgents
      }
    })

    if (!updated) {
      setError('Modification impossible: date introuvable dans Planning Date / Agent.')
      return false
    }

    const sourceSummary = Array.isArray(monthlyGenerationResult?.summary) && monthlyGenerationResult.summary.length
      ? monthlyGenerationResult.summary
      : (Array.isArray(plan?.summary) ? plan.summary : [])
    const updatedSummary = buildSummaryFromPlanningRows(updatedRows, sourceSummary, planningTableAgentNames)

    if (monthlyGenerationResult?.plan_id || Array.isArray(monthlyGenerationResult?.planning_rows)) {
      setMonthlyGenerationResult((prev) => (prev ? {
        ...prev,
        planning_rows: updatedRows,
        summary: updatedSummary
      } : prev))
    } else if (plan) {
      setMonthlyGenerationResult({
        ...plan,
        planning_rows: updatedRows,
        summary: updatedSummary
      })
    }

    if (plan) {
      setPlan((prev) => (prev ? {
        ...prev,
        planning_rows: updatedRows,
        summary: updatedSummary
      } : prev))
    }

    setError('')
    setGenerationStatus('Planning Date / Agent mis a jour. Regenerer le planning journalier pour synchroniser la matrice.')
    return true
  }

  function promptPlanningTableCellHours(agentName, targetDate, currentHours) {
    const defaultValue = Number(currentHours) > 0 ? String(Math.round(Number(currentHours) || 0)) : '8'
    const rawValue = window.prompt(
      `Heures de travail pour ${displayAgentName(agentName)} le ${formatIsoDateToDdMm(targetDate)} :`,
      defaultValue
    )
    if (rawValue === null) return false

    const parsed = Number(String(rawValue).replace(',', '.'))
    if (!Number.isFinite(parsed) || parsed < 0 || parsed > 12) {
      setError('Saisie invalide: entrez un nombre d\'heures entre 0 et 12.')
      return false
    }

    return updatePlanningTableCellHours(agentName, targetDate, parsed)
  }

  function renderPlanningTableContextMenu() {
    if (!cellContextMenu || cellContextMenu.menuType !== 'planning') return null

    const currentHours = Math.max(0, Math.round(Number(cellContextMenu.currentHours) || 0))
    const isOffCell = currentHours <= 0

    return createPortal((
      <div
        ref={contextMenuRef}
        className="matrix-context-menu"
        style={{ left: `${cellContextMenu.x}px`, top: `${cellContextMenu.y}px` }}
        onMouseDown={(e) => e.stopPropagation()}
        onClick={(e) => e.stopPropagation()}
      >
        {isOffCell ? (
          <>
            <button
              className="mini-action"
              type="button"
              disabled={currentHours === 8}
              onClick={() => {
                updatePlanningTableCellHours(cellContextMenu.targetAgent, cellContextMenu.targetDate, 8)
                setCellContextMenu(null)
              }}
            >
              Activer 8H
            </button>
            <button
              className="mini-action"
              type="button"
              disabled={currentHours === 9}
              onClick={() => {
                updatePlanningTableCellHours(cellContextMenu.targetAgent, cellContextMenu.targetDate, 9)
                setCellContextMenu(null)
              }}
            >
              Activer 9H
            </button>
          </>
        ) : null}
        <button
          className="mini-action"
          type="button"
          onClick={() => {
            const changed = promptPlanningTableCellHours(
              cellContextMenu.targetAgent,
              cellContextMenu.targetDate,
              currentHours
            )
            if (changed) setCellContextMenu(null)
          }}
        >
          {isOffCell ? 'Activer...' : 'Editer...'}
        </button>
        {!isOffCell ? (
          <button
            className="mini-action"
            type="button"
            onClick={() => {
              updatePlanningTableCellHours(cellContextMenu.targetAgent, cellContextMenu.targetDate, 0)
              setCellContextMenu(null)
            }}
          >
            Mettre OFF
          </button>
        ) : null}
      </div>
    ), document.body)
  }

  function renderMatrixContextMenu() {
    if (!cellContextMenu || cellContextMenu.menuType === 'planning') return null

    return createPortal((
      <div
        ref={contextMenuRef}
        className="matrix-context-menu"
        style={{ left: `${cellContextMenu.x}px`, top: `${cellContextMenu.y}px` }}
        onMouseDown={(e) => e.stopPropagation()}
        onClick={(e) => e.stopPropagation()}
      >
        <button
          className="mini-action"
          type="button"
          disabled={!Array.isArray(cellContextMenu.cellSlots) || cellContextMenu.cellSlots.length === 0}
          onClick={async () => {
            await handleDeleteCell(cellContextMenu.cellSlots)
            setCellContextMenu(null)
          }}
        >
          Supprimer cellule
        </button>
        <button
          className="mini-action"
          type="button"
          disabled={!Array.isArray(cellContextMenu.cellSlots) || cellContextMenu.cellSlots.length !== 1}
          onClick={() => {
            handleCopyFromCell(cellContextMenu.cellSlots)
            setCellContextMenu(null)
          }}
        >
          Copier
        </button>
        <button
          className="mini-action"
          type="button"
          disabled={!copiedSlotData}
          onClick={async () => {
            await handlePasteToCell(
              cellContextMenu.cellSlots,
              cellContextMenu.targetAgent,
              cellContextMenu.targetDate,
              cellContextMenu.targetHour
            )
            setCellContextMenu(null)
          }}
        >
          Coller
        </button>
        <button
          className="mini-action"
          type="button"
          disabled={!cellContextMenu.isOffForSelectedDay}
          onClick={async () => {
            await handleSwapOffWithWorkingAgent(
              cellContextMenu.targetAgent,
              cellContextMenu.targetDate
            )
            setCellContextMenu(null)
          }}
        >
          Permuter OFF
        </button>
        <button
          className="mini-action"
          type="button"
          disabled={!cellContextMenu.isOffForSelectedDay}
          onClick={async () => {
            await handleActivateOffAsWork(
              cellContextMenu.targetAgent,
              cellContextMenu.targetDate
            )
            setCellContextMenu(null)
          }}
        >
          Activer Travail
        </button>
      </div>
    ), document.body)
  }

  function openCellContextMenu(event, payload) {
    event.preventDefault()
    event.stopPropagation()
    const x = Math.min(event.clientX, window.innerWidth - 220)
    const y = Math.min(event.clientY, window.innerHeight - 140)
    setCellContextMenu({
      ...payload,
      x: Math.max(8, x),
      y: Math.max(8, y)
    })
  }

  function handleRightMouseDownContextMenu(event, payload) {
    if (Number(event?.button) !== 2) return
    openCellContextMenu(event, payload)
  }

  async function handleImportWorkbook() {
    if (!importFile) return
    setImportStatus('Import en cours...')
    try {
      const res = await importWorkbook(importFile)
      await reloadData()
      if (Array.isArray(res.imported_demand) && res.imported_demand.length > 0) {
        const next = {}
        res.imported_demand.forEach((d) => {
          next[`${d.task_id}_${d.day_of_week}_${d.hour}`] = Number(d.percent_required)
        })
        setDemandMap((prev) => ({ ...prev, ...next }))
      }

      if (Array.isArray(res.imported_daily_hours) && res.imported_daily_hours.length > 0) {
        const incoming = res.imported_daily_hours.slice(0, 31)
        setMonthlyHoursInput((prev) => {
          const next = [...prev]
          for (let i = 0; i < 31; i += 1) {
            if (incoming[i] === undefined || incoming[i] === null || incoming[i] === '') continue
            const v = Number(incoming[i])
            if (!Number.isNaN(v)) next[i] = String(v)
          }
          return next
        })
      }

      setImportStatus(
        `Import termine. Tasks ajoutes: ${res.created_tasks}, Agents ajoutes: ${res.created_agents}, Demand: ${res.imported_demand.length}, Demand ignoree: ${res.skipped_demand}, Heures journalieres: ${res.imported_daily_hours_count || 0}`
      );
      setImportFile(null)
    } catch (e) {
      setImportStatus(e?.response?.data?.detail || e?.message || 'Import impossible');
    }
  }

  async function handleImportMonthlyHoursFile(file) {
    if (!file) return
    try {
      const lowerName = String(file.name || '').toLowerCase()
      const normalizeHoursValue = (raw) => {
        const n = Number(raw)
        if (!Number.isFinite(n)) return null
        return Math.max(0, Math.trunc(n))
      }

      const applyParsedHours = (parsedValues) => {
        let applied = 0
        setMonthlyHoursInput((prev) => {
          const next = [...prev]
          for (let i = 0; i < 31; i += 1) {
            if (parsedValues[i] === undefined || parsedValues[i] === null || parsedValues[i] === '') continue
            const v = normalizeHoursValue(parsedValues[i])
            if (v !== null) {
              next[i] = String(v)
              applied += 1
            }
          }
          return next
        })
        return applied
      }

      if (lowerName.endsWith('.xlsx')) {
        // Keep backend parser as primary path (historically reliable for full-month imports).
        let backendUnavailable = false
        try {
          const res = await importWorkbook(file)
          const incoming = Array.isArray(res.imported_daily_hours) ? res.imported_daily_hours.slice(0, 31) : []
          const importedCountRaw = Number(res.imported_daily_hours_count || 0)
          if (incoming.length && importedCountRaw > 0) {
            const importedCount = applyParsedHours(incoming)
            setHoursImportStatus(`Import Excel heures termine: ${importedCount || importedCountRaw} jour(s) mis a jour`)
            return
          }
        } catch (e) {
          const msg = String(e?.response?.data?.detail || e?.message || '').toLowerCase()
          backendUnavailable = msg.includes('network error') || msg.includes('failed to fetch')
          if (!backendUnavailable) {
            // For server-side parse errors, keep backend message and stop.
            setHoursImportStatus(e?.response?.data?.detail || e?.message || 'Import Excel impossible')
            return
          }
        }

        // Fallback local parsing only when backend is unreachable.
        try {
          const buffer = await file.arrayBuffer()
          const workbook = XLSX.read(buffer, { type: 'array' })
          const firstSheetName = workbook.SheetNames?.[0]
          const firstSheet = firstSheetName ? workbook.Sheets[firstSheetName] : null
          const rows = firstSheet ? XLSX.utils.sheet_to_json(firstSheet, { header: 1, raw: true }) : []

          if (Array.isArray(rows) && rows.length > 0) {
            const splitRow = (row) => (Array.isArray(row) ? row : []).map((x) => String(x ?? '').trim())
            const parseDayNumber = (raw) => {
              const text = String(raw ?? '').trim()
              if (!text) return null

              if (/^\d{1,2}$/.test(text)) {
                const day = Number(text)
                return Number.isFinite(day) && day >= 1 && day <= 31 ? day : null
              }

              const sepParts = text.split(/[\/-]/).map((p) => p.trim()).filter(Boolean)
              if (sepParts.length >= 1 && /^\d{1,2}$/.test(sepParts[0])) {
                const day = Number(sepParts[0])
                return Number.isFinite(day) && day >= 1 && day <= 31 ? day : null
              }

              return null
            }

            const isLikelyDaySequenceRow = (cells) => {
              const numeric = cells.slice(0, 31)
                .map((v) => {
                  const n = Number(v)
                  return Number.isFinite(n) ? Math.trunc(n) : null
                })
                .filter((v) => v !== null)
              if (numeric.length < 8) return false
              for (let i = 0; i < Math.min(10, numeric.length); i += 1) {
                if (numeric[i] !== i + 1) return false
              }
              return true
            }

            const headerRow = splitRow(rows[0])
            const headers = headerRow.map((h) => h.toLowerCase().replace(/\s+/g, '_'))
            const parsed = Array.from({ length: 31 }, () => '')
            let applied = 0

            const hasDayHoursHeaders =
              (headers.includes('day') || headers.includes('jour') || headers.includes('date'))
              && (headers.includes('hours') || headers.includes('heures') || headers.includes('heure') || headers.includes('daily_hours'))

            if (hasDayHoursHeaders) {
              const dayIdx = Math.max(headers.indexOf('day'), headers.indexOf('jour'), headers.indexOf('date'))
              const hoursIdx = Math.max(
                headers.indexOf('hours'),
                headers.indexOf('heures'),
                headers.indexOf('heure'),
                headers.indexOf('daily_hours')
              )

              rows.slice(1).forEach((r) => {
                const cols = splitRow(r)
                const dayRaw = cols[dayIdx]
                const hoursRaw = cols[hoursIdx]
                const dayNum = parseDayNumber(dayRaw)
                const hoursNum = normalizeHoursValue(hoursRaw)
                if (Number.isFinite(dayNum) && dayNum >= 1 && dayNum <= 31 && hoursNum !== null) {
                  parsed[dayNum - 1] = String(hoursNum)
                  applied += 1
                }
              })
            } else {
              // Fallback A: two columns (day, hours) without explicit headers.
              rows.forEach((r) => {
                const cols = splitRow(r)
                if (cols.length < 2) return
                const dayNum = parseDayNumber(cols[0])
                const hoursNum = normalizeHoursValue(cols[1])
                if (Number.isFinite(dayNum) && dayNum >= 1 && dayNum <= 31 && hoursNum !== null) {
                  parsed[dayNum - 1] = String(hoursNum)
                }
              })
              applied = parsed.filter((v) => v !== '').length

              // Fallback B: dense horizontal row containing 31 values.
              if (!applied) {
                let bestRow = null
                let bestScore = -1
                rows.slice(0, 20).forEach((r) => {
                  const cols = splitRow(r)
                  if (!cols.length || isLikelyDaySequenceRow(cols)) return
                  const score = cols.slice(0, 40).reduce((acc, cell) => {
                    const n = normalizeHoursValue(cell)
                    return n !== null ? acc + 1 : acc
                  }, 0)
                  if (score > bestScore) {
                    bestScore = score
                    bestRow = cols
                  }
                })

                if (bestRow && bestScore > 0) {
                  bestRow.slice(0, 31).forEach((v, i) => {
                    const n = normalizeHoursValue(v)
                    if (n !== null) parsed[i] = String(n)
                  })
                  applied = parsed.filter((v) => v !== '').length
                }
              }
            }

            if (applied > 0) {
              const localApplied = applyParsedHours(parsed)
              setHoursImportStatus(`Import Excel heures termine: ${localApplied} jour(s) mis a jour`)
              return
            }
          }
        } catch (_) {
          // ignore and show final error below
        }

        if (backendUnavailable) {
          setHoursImportStatus('Import Excel local incomplet. Verifiez le format (31 jours) ou redemarrez le backend.')
          return
        }

        setHoursImportStatus('Aucune heure valide trouvee dans le fichier Excel')
        return
      }

      const text = await file.text()
      const rows = text
        .split(/\r?\n/)
        .map((r) => r.trim())
        .filter(Boolean)

      if (!rows.length) {
        setHoursImportStatus('CSV vide')
        return
      }

      const splitRow = (row) => row.split(/[;,]/).map((x) => x.trim())
      const headers = splitRow(rows[0]).map((h) => h.toLowerCase().replace(/\s+/g, '_'))
      const hasDayHoursHeaders =
        (headers.includes('day') || headers.includes('jour') || headers.includes('date')) &&
        (headers.includes('hours') || headers.includes('heures') || headers.includes('heure') || headers.includes('daily_hours'))

      const parsed = Array.from({ length: 31 }, () => '')
      let applied = 0

      if (hasDayHoursHeaders) {
        const dayIdx = Math.max(headers.indexOf('day'), headers.indexOf('jour'), headers.indexOf('date'))
        const hoursIdx = Math.max(
          headers.indexOf('hours'),
          headers.indexOf('heures'),
          headers.indexOf('heure'),
          headers.indexOf('daily_hours')
        )

        rows.slice(1).forEach((r) => {
          const cols = splitRow(r)
          const dayRaw = cols[dayIdx]
          const hoursRaw = cols[hoursIdx]
          const dayNum = Number(String(dayRaw || '').split('-').pop().split('/')[0])
          const hoursNum = normalizeHoursValue(hoursRaw)
          if (Number.isFinite(dayNum) && dayNum >= 1 && dayNum <= 31 && hoursNum !== null) {
            parsed[dayNum - 1] = String(hoursNum)
            applied += 1
          }
        })
      } else {
        const headersSet = new Set(headers)
        const hasSingleHoursColumn =
          headersSet.has('hours') || headersSet.has('heures') || headersSet.has('heure') || headersSet.has('daily_hours')

        if (hasSingleHoursColumn) {
          const hoursIdx = Math.max(
            headers.indexOf('hours'),
            headers.indexOf('heures'),
            headers.indexOf('heure'),
            headers.indexOf('daily_hours')
          )
          rows.slice(1, 32).forEach((r, i) => {
            const cols = splitRow(r)
            const n = normalizeHoursValue(cols[hoursIdx])
            if (n !== null) {
              parsed[i] = String(n)
              applied += 1
            }
          })
        } else {
          // Fallback format: first row contains up to 31 daily hour values in order.
          const firstValues = splitRow(rows[0])
          firstValues.slice(0, 31).forEach((v, i) => {
            const n = normalizeHoursValue(v)
            if (n !== null) {
              parsed[i] = String(n)
              applied += 1
            }
          })
        }
      }

      if (!applied) {
        setHoursImportStatus('Aucune heure valide trouvee dans le fichier')
        return
      }

      setMonthlyHoursInput((prev) => prev.map((current, idx) => (parsed[idx] !== '' ? parsed[idx] : current)))
      setHoursImportStatus(`Import CSV heures termine: ${applied} jour(s) mis a jour`);
    } catch (e) {
      const msg = e?.response?.data?.detail || e?.message || 'Import heures impossible'
      if (String(msg).toLowerCase().includes('network error')) {
        setHoursImportStatus('Import Excel impossible via reseau. Verifiez le backend (port 8002) ou utilisez un fichier CSV.')
      } else {
        setHoursImportStatus(msg)
      }
    }
  }

  async function handleImportMinAgentsFile(file) {
    if (!file) return

    try {
      setMinAgentsImportStatus('Import pourcentage task en cours...')

      const buffer = await file.arrayBuffer()
      const workbook = XLSX.read(buffer, { type: 'array' })
      const firstSheetName = workbook.SheetNames?.[0]
      const firstSheet = firstSheetName ? workbook.Sheets[firstSheetName] : null
      if (!firstSheet) {
        setMinAgentsImportStatus('Fichier Excel vide ou feuille introuvable')
        return
      }

      const rows = XLSX.utils.sheet_to_json(firstSheet, { header: 1, raw: true, defval: '' })
      if (!Array.isArray(rows) || rows.length < 2) {
        setMinAgentsImportStatus('Le fichier doit contenir une ligne d\'heures et au moins une ligne de task')
        return
      }

      const headerRow = rows[0] || []
      const parsedHours = headerRow
        .slice(1)
        .map((cell, index) => ({ index: index + 1, hour: parseHourSpreadsheetValue(cell) }))
        .filter((item) => Number.isFinite(item.hour))

      if (!parsedHours.length) {
        setMinAgentsImportStatus('Aucune heure valide trouvee dans la premiere ligne du fichier')
        return
      }

      const dayIndexes = [...bloc6DayIndexes]
      const hoursByDayIndex = dayIndexes.map((dayIndex) => new Set(getDayHoursFromBlock2(dayIndex).map((h) => Number(h))))
      const taskLookup = new Map(
        tasks.map((task) => [normalizeTaskName(task.name), task])
      )

      const updates = {}
      const unknownTasks = new Set()
      const skippedHours = new Set()
      let applied = 0

      rows.slice(1).forEach((row) => {
        const importedTaskName = String(row?.[0] || '').trim()
        if (!importedTaskName) return

        const normalizedImportedTask = normalizeTaskName(importedTaskName)
        let matchedTask = taskLookup.get(normalizedImportedTask)
        if (!matchedTask) {
          matchedTask = tasks.find((task) => {
            const normalizedExistingTask = normalizeTaskName(task.name)
            return normalizedImportedTask.includes(normalizedExistingTask) || normalizedExistingTask.includes(normalizedImportedTask)
          })
        }

        if (!matchedTask) {
          unknownTasks.add(importedTaskName)
          return
        }

        parsedHours.forEach(({ index, hour }) => {
          const normalizedHour = Number(hour)
          const rawValue = row[index]
          const numericValue = parsePercentageSpreadsheetValue(rawValue)
          if (numericValue === null) return

          let matchedAtLeastOneDay = false
          dayIndexes.forEach((dayIndex) => {
            if (!hoursByDayIndex[dayIndex].has(normalizedHour)) return
            updates[`${matchedTask.id}_${dayIndex}_${normalizedHour}`] = numericValue
            applied += 1
            matchedAtLeastOneDay = true
          })

          if (!matchedAtLeastOneDay) {
            skippedHours.add(toHourLabel(normalizedHour))
          }
        })
      })

      if (!applied) {
        setMinAgentsImportStatus('Aucune cellule valide importee pour le jour actif')
        return
      }

      // Store imported percentages in one update, then compute min agents from the same source.
      const nextDemandMap = { ...demandMap, ...updates }
      setDemandMap(nextDemandMap)
      dayIndexes.forEach((dayIndex) => {
        calculateMinAgentsFromDemandForDay(dayIndex, nextDemandMap)
      })

      const statusParts = [`Import pourcentage task termine: ${applied} cellule(s) sur tous les jours`]
      if (unknownTasks.size) statusParts.push(`tasks ignorees: ${Array.from(unknownTasks).join(', ')}`)
      if (skippedHours.size) statusParts.push(`heures hors plage du jour actif: ${Array.from(skippedHours).join(', ')}`)
      setMinAgentsImportStatus(statusParts.join(' | '))
    } catch (e) {
      setMinAgentsImportStatus(e?.message || 'Import Excel des minimums impossible')
    }
  }

  const totalAssignedHours = useMemo(() => {
    if (!plan?.summary) return 0
    return plan.summary.reduce((acc, x) => acc + x.assigned_hours, 0)
  }, [plan])

  const interactions = useMemo(() => {
    if (!plan?.schedule) return 0
    return plan.schedule.filter((x) => x.slot_type === 'work').length
  }, [plan])

  const scheduleMatrix = useMemo(() => {
    if (!plan?.schedule) return {}
    const matrix = {}
    plan.schedule.forEach((slot) => {
      if (!matrix[slot.agent_name]) matrix[slot.agent_name] = {}
      const key = `${slot.date}_${slot.hour}`
      if (!matrix[slot.agent_name][key]) matrix[slot.agent_name][key] = []
      matrix[slot.agent_name][key].push(slot)
    })
    return matrix
  }, [plan])

  const matrixColumns = useMemo(() => {
    if (!plan?.schedule) return []
    const set = new Set(
      plan.schedule
        .filter((x) => {
          const h = Number(x.hour)
          // keep only full hours: raw minutes divisible by 60, or raw integer ≤ 24
          return h <= 24 || h % 60 === 0
        })
        .map((x) => `${x.date}_${x.hour}`)
    )
    return Array.from(set).sort((a, b) => {
      const [da, ha] = a.split('_')
      const [db, hb] = b.split('_')
      if (da < db) return -1
      if (da > db) return 1
      return Number(ha) - Number(hb)
    })
  }, [plan])

  const filteredMatrixColumns = useMemo(() => {
    return matrixColumns.filter((c) => !matrixFilterDate || c.startsWith(matrixFilterDate))
  }, [matrixColumns, matrixFilterDate])

  const matrixFilterOptions = useMemo(() => {
    const daysInMonth = new Date(Number(year), Number(month), 0).getDate()
    return Array.from({ length: daysInMonth }, (_, index) => {
      const day = index + 1
      const target = `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`
      return {
        label: String(day),
        target
      }
    })
  }, [year, month])

  const allAgentNames = useMemo(() => {
    const seen = new Set()
    const orderedNames = []

    const appendName = (name) => {
      const canonicalName = canonicalPlanningAgentName(name)
      if (!canonicalName || seen.has(canonicalName)) return
      seen.add(canonicalName)
      orderedNames.push(canonicalName)
    }

    ;(agents || []).forEach((agent) => appendName(agent?.name))
    Object.keys(scheduleMatrix || {}).forEach((name) => appendName(name))

    const planningRows = Array.isArray(monthlyGenerationResult?.planning_rows)
      ? monthlyGenerationResult.planning_rows
      : (Array.isArray(plan?.planning_rows) ? plan.planning_rows : [])

    planningRows.forEach((row) => {
      const perAgent = row?.per_agent && typeof row.per_agent === 'object'
        ? row.per_agent
        : (row?.perAgent && typeof row.perAgent === 'object' ? row.perAgent : {})
      Object.keys(perAgent || {}).forEach((name) => appendName(name))
    })

    return orderedNames
  }, [agents, scheduleMatrix, monthlyGenerationResult, plan])

  const planningTableAgentNames = useMemo(() => getPlanningColumnAgentNames(allAgentNames), [allAgentNames])

  const visibleMatrixAgents = useMemo(() => {
    if (!matrixFilterDate) return Object.keys(scheduleMatrix)
    return allAgentNames
  }, [scheduleMatrix, allAgentNames, matrixFilterDate])

  const orderedMatrixAgents = useMemo(() => {
    const working = []
    const off = []

    visibleMatrixAgents.forEach((agent) => {
      const agentSlots = scheduleMatrix[agent] || {}
      const isOffInCurrentView = filteredMatrixColumns.every(
        (col) => !(agentSlots[col] && agentSlots[col].length)
      )
      if (isOffInCurrentView) off.push(agent)
      else working.push(agent)
    })

    return [...working, ...off]
  }, [visibleMatrixAgents, scheduleMatrix, filteredMatrixColumns])

  const agentTotalHoursByView = useMemo(() => {
    const totals = {}
    orderedMatrixAgents.forEach((agent) => {
      let hours = 0
      filteredMatrixColumns.forEach((c) => {
        const cellSlots = scheduleMatrix[agent]?.[c] || []
        if (cellSlots.some((slot) => slot?.slot_type === 'work')) {
          hours += 1
        }
      })
      totals[agent] = hours
    })
    return totals
  }, [orderedMatrixAgents, filteredMatrixColumns, scheduleMatrix])

  const staffingByCell = useMemo(() => {
    const map = {}
    if (!plan?.schedule) return map
    plan.schedule.forEach((s) => {
      if (s.slot_type !== 'work') return
      const key = `${s.date}_${s.hour}`
      map[key] = (map[key] || 0) + 1
    })
    return map
  }, [plan])

  const coverageCells = useMemo(() => {
    return matrixColumns.map((k) => {
      const [date, hour] = k.split('_')
      const staffed = staffingByCell[k] || 0
      const required = requiredForDateHour(date, Number(hour))
      const ratio = required === 0 ? 1 : staffed / required
      return { key: k, date, hour: Number(hour), staffed, required, ratio }
    })
  }, [matrixColumns, staffingByCell, tasks, agents, demandMap])

  const totalsByDate = useMemo(() => {
    const map = {}
    coverageCells.forEach((c) => {
      if (!map[c.date]) map[c.date] = { demand: 0, staffing: 0 }
      map[c.date].demand += c.required
      map[c.date].staffing += c.staffed
    })
    return map
  }, [coverageCells])

  const agentWorkedDays = useMemo(() => {
    if (!plan?.schedule) return {}
    const map = {}
    for (const s of plan.schedule) {
      if (s.slot_type !== 'work') continue
      if (!map[s.agent_name]) map[s.agent_name] = new Set()
      map[s.agent_name].add(s.date)
    }
    const result = {}
    for (const [name, dates] of Object.entries(map)) {
      result[name] = dates.size
    }
    return result
  }, [plan])

  const totalPlanDays = useMemo(() => {
    if (!plan?.schedule) return 0
    return new Set(plan.schedule.map((s) => s.date)).size
  }, [plan])

  const c10SundayDates = useMemo(() => {
    if (!plan?.schedule?.length) return new Set()

    const byDate = {}
    for (const slot of plan.schedule) {
      if (slot?.slot_type !== 'work') continue
      const dateValue = String(slot?.date || '')
      if (!dateValue) continue
      if (!byDate[dateValue]) byDate[dateValue] = []
      byDate[dateValue].push(slot)
    }

    const result = new Set()
    for (const [dateValue, slots] of Object.entries(byDate)) {
      const dateObj = new Date(`${dateValue}T00:00:00`)
      if (Number.isNaN(dateObj.getTime()) || dateObj.getDay() !== 0) continue

      const workedAgents = new Set(slots.map((slot) => String(slot?.agent_name || '')).filter(Boolean))
      const workedHours = new Set(slots.map((slot) => Number(slot?.hour)).filter((hour) => Number.isFinite(hour)))
      const isC10Sunday = (
        workedAgents.size === 3
        && workedHours.size === 5
        && [480, 540, 600, 660, 720].every((hour) => workedHours.has(hour))
      )

      if (isC10Sunday) result.add(dateValue)
    }

    return result
  }, [plan])

  const agentOffDaysMap = useMemo(() => {
    if (!plan?.schedule?.length) return {}

    const allDates = Array.from(new Set(plan.schedule.map((s) => String(s?.date || '')).filter(Boolean))).sort()
    const workedByAgent = {}

    for (const s of plan.schedule) {
      if (s.slot_type !== 'work') continue
      const agentName = String(s.agent_name || '')
      const dateValue = String(s.date || '')
      if (!agentName || !dateValue) continue
      if (!workedByAgent[agentName]) workedByAgent[agentName] = new Set()
      workedByAgent[agentName].add(dateValue)
    }

    const formatOffDate = (isoDate) => {
      const [y, m, d] = String(isoDate || '').split('-')
      if (!y || !m || !d) return String(isoDate || '')
      return `${d}/${m}`
    }

    const result = {}
    for (const item of plan.summary || []) {
      const name = String(item?.agent_name || '')
      if (!name) continue
      const workedSet = workedByAgent[name] || new Set()
      const offDates = allDates.filter(
        (dateValue) => !workedSet.has(dateValue)
      )
      result[name] = offDates.map(formatOffDate)
    }
    return result
  }, [plan, c10SundayDates])

  const effectiveMonthlySummary = useMemo(() => {
    const sourceSummary = plan?.summary?.length ? plan.summary : (monthlyGenerationResult?.summary || [])
    const byCanonical = new Map()

    ;(sourceSummary || []).forEach((item) => {
      const canonicalName = canonicalPlanningAgentName(item?.agent_name)
      if (!canonicalName) return
      const previous = byCanonical.get(canonicalName) || {
        agent_name: canonicalName,
        assigned_hours: 0,
        target_hours: 0
      }
      byCanonical.set(canonicalName, {
        agent_name: canonicalName,
        assigned_hours: Number(previous.assigned_hours || 0) + (Number(item?.assigned_hours) || 0),
        target_hours: Number(previous.target_hours || 0) + (Number(item?.target_hours) || 0)
      })
    })

    return Array.from(byCanonical.values())
  }, [plan, monthlyGenerationResult])

  // For monthly planning: compute worked days from planning_rows
  const agentWorkedDaysFromMonthly = useMemo(() => {
    const rows = Array.isArray(monthlyGenerationResult?.planning_rows) ? monthlyGenerationResult.planning_rows : (plan?.planning_rows || [])
    if (!rows.length) return {}

    const map = {}
    for (const row of rows) {
      const sourcePerAgent = row?.per_agent && typeof row.per_agent === 'object'
        ? row.per_agent
        : (row?.perAgent && typeof row.perAgent === 'object' ? row.perAgent : {})
      const perAgent = buildCanonicalPerAgentMap(sourcePerAgent)
      for (const agentName in perAgent) {
        const hours = Number(perAgent[agentName]) || 0
        if (hours > 0) {
          if (!map[agentName]) map[agentName] = 0
          map[agentName] += 1
        }
      }
    }
    return map
  }, [monthlyGenerationResult, plan])

  // For monthly planning: compute OFF days from planning_rows
  const agentOffDaysFromMonthly = useMemo(() => {
    const rows = Array.isArray(monthlyGenerationResult?.planning_rows) ? monthlyGenerationResult.planning_rows : (plan?.planning_rows || [])
    if (!rows.length) return {}

    const result = {}
    const formatOffDate = (isoDate) => {
      const [y, m, d] = String(isoDate || '').split('-')
      if (!y || !m || !d) return String(isoDate || '')
      return `${d}/${m}`
    }

    // Get all agents from the summary
    const allSummary = effectiveMonthlySummary

    for (const summaryItem of allSummary) {
      const agentName = canonicalPlanningAgentName(summaryItem?.agent_name)
      if (!agentName) continue

      const offDateLabels = []
      for (const row of rows) {
        const sourcePerAgent = row?.per_agent && typeof row.per_agent === 'object'
          ? row.per_agent
          : (row?.perAgent && typeof row.perAgent === 'object' ? row.perAgent : {})
        const canonicalPerAgent = buildCanonicalPerAgentMap(sourcePerAgent)
        const hours = Number(canonicalPerAgent?.[agentName] || 0)
        if (hours === 0) {
          offDateLabels.push(formatOffDate(row?.date))
        }
      }
      result[agentName] = offDateLabels
    }

    return result
  }, [monthlyGenerationResult, plan, effectiveMonthlySummary])

  // Use appropriate source: either schedule-based or planning_rows-based
  const effectiveAgentWorkedDays = useMemo(() => {
    if (plan?.schedule?.length) return agentWorkedDays
    return agentWorkedDaysFromMonthly
  }, [plan, agentWorkedDays, agentWorkedDaysFromMonthly])

  const effectiveAgentOffDaysMap = useMemo(() => {
    if (plan?.schedule?.length) return agentOffDaysMap
    return agentOffDaysFromMonthly
  }, [plan, agentOffDaysMap, agentOffDaysFromMonthly])

  const totalAgentHoursCurrentView = useMemo(() => {
    return orderedMatrixAgents.reduce((acc, agent) => acc + (agentTotalHoursByView[agent] || 0), 0)
  }, [orderedMatrixAgents, agentTotalHoursByView])

  const selectedMatrixDayIndex = useMemo(() => {
    if (!matrixFilterDate) return null
    const parts = String(matrixFilterDate).split('-')
    const day = Number(parts[2])
    if (!Number.isFinite(day) || day < 1 || day > 31) return null
    return day - 1
  }, [matrixFilterDate])

  const planDailyRequiredHours = useMemo(() => {
    const values = plan?.config_snapshot?.daily_required_hours
    if (!Array.isArray(values)) return []
    return values.map((value) => Number(value) || 0)
  }, [plan])

  const etpDailyHoursSource = useMemo(() => {
    const hasPlanSnapshot = planDailyRequiredHours.some((value) => Number(value) > 0)
    if (hasPlanSnapshot) return planDailyRequiredHours

    const absenceAdjustedHours = monthlyHoursIncludingAbsence.slice(0, daysInSelectedMonth).map((value) => Number(value) || 0)
    const hasAbsenceAdjustedHours = absenceAdjustedHours.some((value) => value > 0)
    if (hasAbsenceAdjustedHours) return absenceAdjustedHours

    return monthlyHoursInput.slice(0, daysInSelectedMonth).map((value) => Number(value) || 0)
  }, [monthlyHoursIncludingAbsence, monthlyHoursInput, planDailyRequiredHours, daysInSelectedMonth])

  const selectedMatrixDayEtp = useMemo(() => {
    if (selectedMatrixDayIndex === null) return null
    const dailyHours = Number(etpDailyHoursSource[selectedMatrixDayIndex]) || 0
    return Math.round(((dailyHours / 8) || 0) * 100) / 100
  }, [etpDailyHoursSource, selectedMatrixDayIndex])

  const planningDateAgentRows = useMemo(() => {
    const daysInMonth = new Date(Number(year), Number(month), 0).getDate()
    const dateKeys = Array.from({ length: daysInMonth }, (_, idx) => {
      const day = idx + 1
      return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`
    })

    const summaryRows = Array.isArray(monthlyGenerationResult?.planning_rows)
      ? monthlyGenerationResult.planning_rows
      : (Array.isArray(plan?.planning_rows) ? plan.planning_rows : null)
    const hasCompleteSummaryRows = Array.isArray(summaryRows) && summaryRows.length >= dateKeys.length

    if (hasCompleteSummaryRows) {
      const rowsByDate = new Map(
        summaryRows.map((row) => {
          const sourcePerAgent = row?.per_agent && typeof row.per_agent === 'object'
            ? row.per_agent
            : (row?.perAgent && typeof row.perAgent === 'object' ? row.perAgent : {})
          const canonicalPerAgent = buildCanonicalPerAgentMap(sourcePerAgent)
          return [String(row?.date || ''), {
            perAgent: canonicalPerAgent,
            generatedTotal: Number(row?.generated_total ?? row?.generatedTotal ?? Object.values(canonicalPerAgent).reduce((acc, value) => acc + (Number(value) || 0), 0)),
            activeAgents: Number(row?.active_agents ?? row?.activeAgents ?? Object.values(canonicalPerAgent).filter((value) => Number(value) > 0).length)
          }]
        })
      )

      return dateKeys.map((dateValue, index) => {
        const source = rowsByDate.get(dateValue) || { perAgent: {}, generatedTotal: 0, activeAgents: 0 }
        const perAgent = {}
        let generatedTotal = 0
        let activeAgents = 0
        const requiredHours = Number(monthlyHoursInput[index] || 0)
        const hoursToPlan = Number(monthlyHoursToPlan[index] || 0)

        planningTableAgentNames.forEach((agentName) => {
          const worked = Number(source.perAgent?.[agentName] || 0)
          perAgent[agentName] = worked
          generatedTotal += worked
          if (worked > 0) activeAgents += 1
        })

        return {
          date: dateValue,
          requiredHours,
          objective: hoursToPlan,
          etp: Math.round(Number(etpDailyHoursSource[index] || 0) / 8),
          generatedTotal: Number(source.generatedTotal || generatedTotal),
          activeAgents: Number(source.activeAgents || activeAgents),
          perAgent
        }
      })
    }

    const scheduleToUse = monthlyGenerationResult?.schedule?.length ? monthlyGenerationResult.schedule : (plan?.schedule?.length ? plan.schedule : null)
    if (!scheduleToUse?.length) return []

    const workHoursByDateAgent = {}
    ;(scheduleToUse || []).forEach((slot) => {
      if (slot?.slot_type !== 'work') return
      const dateValue = String(slot?.date || '')
      const agentName = canonicalPlanningAgentName(String(slot?.agent_name || ''))
      if (!dateValue || !agentName) return
      if (!workHoursByDateAgent[dateValue]) workHoursByDateAgent[dateValue] = {}
      workHoursByDateAgent[dateValue][agentName] = (workHoursByDateAgent[dateValue][agentName] || 0) + 1
    })

    return dateKeys.map((dateValue, index) => {
      const perAgent = {}
      let generatedTotal = 0
      let activeAgents = 0
      const requiredHours = Number(monthlyHoursInput[index] || 0)
      const hoursToPlan = Number(monthlyHoursToPlan[index] || 0)
      planningTableAgentNames.forEach((agentName) => {
        const worked = Number(workHoursByDateAgent?.[dateValue]?.[agentName] || 0)
        perAgent[agentName] = worked
        generatedTotal += worked
        if (worked > 0) activeAgents += 1
      })
      return {
        date: dateValue,
        requiredHours,
        objective: hoursToPlan,
        etp: Math.round(Number(etpDailyHoursSource[index] || 0) / 8),
        generatedTotal,
        activeAgents,
        perAgent
      }
    })
  }, [monthlyGenerationResult, plan, year, month, planningTableAgentNames, etpDailyHoursSource, monthlyHoursInput, monthlyHoursToPlan])

  const hasMonthlyPlanningRows = planningDateAgentRows.length > 0
  const selectedBloc6PlanningRow = useMemo(() => {
    return planningDateAgentRows.find((row) => String(row?.date || '') === String(selectedBloc6Date || '')) || null
  }, [planningDateAgentRows, selectedBloc6Date])
  const selectedMatrixPlanningRow = useMemo(() => {
    if (!matrixFilterDate) return null
    return planningDateAgentRows.find((row) => String(row?.date || '') === String(matrixFilterDate || '')) || null
  }, [planningDateAgentRows, matrixFilterDate])
  const selectedMatrixRequiredTotal = useMemo(() => {
    if (!matrixFilterDate) return 0
    return filteredMatrixColumns.reduce((sum, colKey) => {
      const [targetDate, targetHourRaw] = String(colKey || '').split('_')
      return sum + (Number(getTotalMinAgentsForDateHour(targetDate, Number(targetHourRaw))) || 0)
    }, 0)
  }, [matrixFilterDate, filteredMatrixColumns, planningDateAgentRows, demandMap, minAgentsMap, globalHourPercentMap, tasks])

  const firstBloc6DateWithSavedGlobalPercent = useMemo(() => {
    return bloc6MonthDates.find((dateValue) => {
      const prefix = `${String(dateValue)}_`
      return Object.keys(globalHourPercentMap).some((key) => String(key).startsWith(prefix))
    }) || null
  }, [bloc6MonthDates, globalHourPercentMap])

  useEffect(() => {
    if (!monthlyGenerationResult?.plan_id && !plan?.plan_id) {
      return
    }

    if (!bloc6MonthDates.length) {
      setSelectedBloc6Date(null)
      return
    }

    if (selectedBloc6Date && bloc6MonthDates.includes(selectedBloc6Date)) {
      return
    }

    const preferredDate = firstBloc6DateWithSavedGlobalPercent || planningDateAgentRows[0]?.date || bloc6MonthDates[0]
    setSelectedBloc6Date(preferredDate)
    setActiveDemandDay(dayIndexFromDate(preferredDate))
  }, [bloc6MonthDates, planningDateAgentRows, selectedBloc6Date, firstBloc6DateWithSavedGlobalPercent, monthlyGenerationResult, plan])

  function selectBloc6Date(dateValue) {
    const nextDate = String(dateValue || '')
    if (!nextDate) return
    setSelectedBloc6Date(nextDate)
    setActiveDemandDay(dayIndexFromDate(nextDate))
  }

  function findFirstBloc6DateForDay(dayIndex) {
    const matchingDate = bloc6MonthDates.find((dateValue) => dayIndexFromDate(dateValue) === Number(dayIndex))
    return matchingDate || bloc6MonthDates[0] || null
  }

  const totalMinAgentsByHour = useMemo(() => {
    const totals = {}
    currentHours.forEach((hour) => {
      totals[hour] = Number(getTotalMinAgentsForDateHour(selectedBloc6Date, hour)) || 0
    })
    return totals
  }, [currentHours, tasks, selectedBloc6Date, demandMap, minAgentsMap, globalHourPercentMap, planningDateAgentRows])

  const weeklyTotalsBySundayDate = useMemo(
    () => buildWeeklyTotalsAfterSundays(planningDateAgentRows, planningTableAgentNames),
    [planningDateAgentRows, planningTableAgentNames]
  )
  const displayedPlannedHours = useMemo(() => {
    if (plan?.summary?.length) return Math.round(totalAssignedHours)
    return planningDateAgentRows.reduce((acc, row) => acc + Number(row?.generatedTotal || 0), 0)
  }, [plan, totalAssignedHours, planningDateAgentRows])

  const conditionChecks = useMemo(() => {
    const checks = Array.isArray(plan?.condition_checks) ? plan.condition_checks : []
    const order = { C1: 1, C2: 2, C3: 3, C4: 4, C5: 5, C6: 6, C7: 7, C8: 8 }
    return [...checks]
      .filter((item) => order[item?.condition] !== undefined)
      .sort((a, b) => (order[a.condition] || 99) - (order[b.condition] || 99))
  }, [plan])

  const agentLostDaysMap = useMemo(() => {
    if (!effectiveMonthlySummary.length) return {}

    const monthDateLabels = Array.from({ length: daysInSelectedMonth }, (_, idx) => {
      const day = idx + 1
      return `${String(day).padStart(2, '0')}/${String(month).padStart(2, '0')}`
    })

    const workedByAgent = {}
    ;(planningDateAgentRows || []).forEach((row) => {
      const dateLabel = formatIsoDateToDdMm(row?.date)
      if (!dateLabel) return

      planningTableAgentNames.forEach((agentName) => {
        const worked = Number(row?.perAgent?.[agentName] || 0)
        if (worked <= 0) return
        if (!workedByAgent[agentName]) workedByAgent[agentName] = new Set()
        workedByAgent[agentName].add(dateLabel)
      })
    })

    const out = {}
    const summaryToUse = effectiveMonthlySummary
    ;(summaryToUse || []).forEach((s) => {
      const agentName = canonicalPlanningAgentName(s?.agent_name)
      if (!agentName) return
      const workedSet = workedByAgent[agentName] || new Set()
      const offSet = new Set(effectiveAgentOffDaysMap[agentName] || [])
      const lostDates = monthDateLabels.filter((label) => !workedSet.has(label) && !offSet.has(label))
      out[agentName] = {
        count: lostDates.length,
        dates: lostDates
      }
    })

    return out
  }, [planningDateAgentRows, planningTableAgentNames, daysInSelectedMonth, month, effectiveAgentOffDaysMap, effectiveMonthlySummary])

  function formatIsoDateToDdMm(isoDate) {
    const [yyyy, mm, dd] = String(isoDate || '').split('-')
    if (!yyyy || !mm || !dd) return String(isoDate || '')
    return `${dd}/${mm}`
  }

  function isSundayIsoDate(isoDate) {
    const dateObj = new Date(`${String(isoDate || '')}T00:00:00`)
    if (Number.isNaN(dateObj.getTime())) return false
    return dateObj.getDay() === 0
  }

  function handleExportBloc7Excel() {
    if (!plan?.schedule?.length) {
      setError('Export impossible: aucun planning genere.')
      return
    }

    const firstSlotByColumn = {}
    ;(plan.schedule || []).forEach((slot) => {
      const key = `${slot.date}_${slot.hour}`
      if (!firstSlotByColumn[key]) firstSlotByColumn[key] = slot
    })

    const matrixColumnMeta = matrixColumns.map((colKey) => {
      const [targetDate, targetHourRaw] = colKey.split('_')
      const targetHour = Number(targetHourRaw)
      const sampleSlot = firstSlotByColumn[colKey]
      const timeLabel = getSlotTimeLabel(sampleSlot || { hour: targetHour })
      const label = `${formatIsoDateToDdMm(targetDate)} ${timeLabel}`
      return { key: colKey, date: targetDate, hour: targetHour, label }
    })

    const exportAgents = [...allAgentNames]

    const matrixRows = exportAgents.map((agent) => {
      const agentSlots = scheduleMatrix[agent] || {}
      const row = { Agent: agent }

      matrixColumnMeta.forEach((col) => {
        const cellSlots = agentSlots[col.key] || []
        row[col.label] = buildMatrixCellDisplay(cellSlots).label
      })

      const agentWorkHours = matrixColumnMeta.reduce((acc, col) => {
        const cellSlots = agentSlots[col.key] || []
        return acc + (cellSlots.some((slot) => slot?.slot_type === 'work') ? 1 : 0)
      }, 0)
      row['Total heures'] = formatHoursToHHMM(agentWorkHours)
      return row
    })

    const exportTotalHours = exportAgents.reduce((acc, agent) => {
      const agentSlots = scheduleMatrix[agent] || {}
      return acc + matrixColumnMeta.reduce((innerAcc, col) => {
        const cellSlots = agentSlots[col.key] || []
        return innerAcc + (cellSlots.some((slot) => slot?.slot_type === 'work') ? 1 : 0)
      }, 0)
    }, 0)

    const totalHoursRow = { Agent: 'Somme total heures' }
    matrixColumnMeta.forEach((col) => {
      totalHoursRow[col.label] = ''
    })
    totalHoursRow['Total heures'] = formatHoursToHHMM(exportTotalHours)
    matrixRows.push(totalHoursRow)

    const totalAgentsByHourRow = { Agent: 'Total agent/Heure' }
    matrixColumnMeta.forEach((col) => {
      const count = exportAgents.filter((agent) => {
        const agentSlots = scheduleMatrix[agent] || {}
        const cellSlots = agentSlots[col.key] || []
        return cellSlots.some((slot) => slot?.slot_type === 'work')
      }).length
      totalAgentsByHourRow[col.label] = count
    })
    totalAgentsByHourRow['Total heures'] = matrixColumnMeta.reduce((sum, col) => sum + (Number(totalAgentsByHourRow[col.label]) || 0), 0)
    matrixRows.push(totalAgentsByHourRow)

    const summaryRows = effectiveMonthlySummary.map((s) => {
      const offDays = effectiveAgentOffDaysMap[s.agent_name] || []
      const workedDays = effectiveAgentWorkedDays[s.agent_name] || 0
      const lostInfo = agentLostDaysMap[s.agent_name] || { count: 0, dates: [] }
      return {
        Agent: s.agent_name,
        'Total heures (mois)': formatHoursToHHMM(s.assigned_hours || 0),
        'Jours travailles': workedDays,
        'Jours off': offDays.join(', ') || '-',
        'Total jours off': offDays.length,
        'Jours perdus': `${lostInfo.count}${lostInfo.dates.length ? ` | ${lostInfo.dates.join(', ')}` : ''}`
      }
    })

    const planningDateRows = planningDateAgentRows.map((row) => {
      const exportRow = {
        Date: formatIsoDateToDdMm(row.date)
      }
      allAgentNames.forEach((agentName) => {
        const worked = Number(row.perAgent?.[agentName] || 0)
        exportRow[agentName] = worked > 0 ? `${worked}h` : 'OFF'
      })
      exportRow['ETP'] = typeof row.etp === 'number' ? row.etp : ''
      exportRow['Heures à planifier'] = `${Math.floor(Number(row.objective || 0))}H`
      exportRow['Heures requises'] = `${Number(row.requiredHours || 0)}h`
      exportRow['Chat + Ligne Cot'] = Number(safeChatLineCot || 0)
      exportRow['Heures réelles'] = `${Number(row.generatedTotal || 0)}h`
      exportRow['Agent Planifier'] = Number(row.activeAgents || 0)
      return exportRow
    })

    const wb = XLSX.utils.book_new()
    const wsMatrix = XLSX.utils.json_to_sheet(matrixRows)
    const wsPlanningDateAgent = XLSX.utils.json_to_sheet(
      planningDateRows.length ? planningDateRows : [{ Info: 'Aucune donnee' }]
    )
    const wsSummary = XLSX.utils.json_to_sheet(summaryRows.length ? summaryRows : [{ Info: 'Aucune donnee' }])
    XLSX.utils.book_append_sheet(wb, wsMatrix, 'Bloc7_Matrice')
    XLSX.utils.book_append_sheet(wb, wsPlanningDateAgent, 'Planning_Date_Agent')
    XLSX.utils.book_append_sheet(wb, wsSummary, 'Total_Heures_Agent')

    XLSX.writeFile(wb, `bloc7_matrice_total_heures_mois_complet.xlsx`)
    setError('')
  }

  function handleExportBloc7Pdf() {
    if (!plan?.schedule?.length) {
      setError('Export PDF impossible: aucun planning genere.')
      return
    }

    const firstSlotByColumn = {}
    ;(plan.schedule || []).forEach((slot) => {
      const key = `${slot.date}_${slot.hour}`
      if (!firstSlotByColumn[key]) firstSlotByColumn[key] = slot
    })

    const matrixColumnMeta = matrixColumns.map((colKey) => {
      const [targetDate, targetHourRaw] = colKey.split('_')
      const targetHour = Number(targetHourRaw)
      const sampleSlot = firstSlotByColumn[colKey]
      const timeLabel = getSlotTimeLabel(sampleSlot || { hour: targetHour })
      const label = `${formatIsoDateToDdMm(targetDate)} ${timeLabel}`
      return { key: colKey, date: targetDate, hour: targetHour, label }
    })

    const exportAgents = [...allAgentNames]

    // Groupe les colonnes par semaine (lundi comme debut de semaine)
    const getMondayKey = (dateStr) => {
      const d = new Date(dateStr + 'T00:00:00')
      const day = d.getDay()
      const diff = day === 0 ? -6 : 1 - day
      d.setDate(d.getDate() + diff)
      return d.toISOString().slice(0, 10)
    }
    const weekGroupsMap = new Map()
    const dayGroupsMap = new Map()
    matrixColumnMeta.forEach((col) => {
      const mon = getMondayKey(col.date)
      if (!weekGroupsMap.has(mon)) weekGroupsMap.set(mon, [])
      weekGroupsMap.get(mon).push(col)
      if (!dayGroupsMap.has(col.date)) dayGroupsMap.set(col.date, [])
      dayGroupsMap.get(col.date).push(col)
    })

    // Construit les lignes d'une journee pour le PDF (colonnes = creneaux horaires)
    const buildDayMatrixRows = (dayCols) => exportAgents.map((agent) => {
      const agentSlots = scheduleMatrix[agent] || {}
      const row = { Agent: agent }
      dayCols.forEach((col) => {
        const timeLabel = getSlotTimeLabel({ hour: col.hour })
        const cellSlots = agentSlots[col.key] || []
        row[timeLabel] = buildMatrixCellDisplay(cellSlots).label
      })
      const dayHours = dayCols.reduce((acc, col) => {
        const cellSlots = agentSlots[col.key] || []
        return acc + (cellSlots.some((s) => s?.slot_type === 'work') ? 1 : 0)
      }, 0)
      row['Total'] = formatHoursToHHMM(dayHours)
      return row
    })

    const planningDateRows = planningDateAgentRows.map((row) => {
      const exportRow = {
        Date: formatIsoDateToDdMm(row.date)
      }
      allAgentNames.forEach((agentName) => {
        const worked = Number(row.perAgent?.[agentName] || 0)
        exportRow[agentName] = worked > 0 ? `${worked}h` : 'OFF'
      })
      exportRow['ETP'] = typeof row.etp === 'number' ? row.etp : ''
      exportRow['Heures à planifier'] = `${Math.floor(Number(row.objective || 0))}H`
      exportRow['Heures requises'] = `${Number(row.requiredHours || 0)}h`
      exportRow['Chat + Ligne Cot'] = Number(safeChatLineCot || 0)
      exportRow['Heures réelles'] = `${Number(row.generatedTotal || 0)}h`
      exportRow['Agent Planifier'] = Number(row.activeAgents || 0)
      return exportRow
    })

    const summaryRows = effectiveMonthlySummary.map((s) => {
      const offDays = effectiveAgentOffDaysMap[s.agent_name] || []
      const workedDays = effectiveAgentWorkedDays[s.agent_name] || 0
      const lostInfo = agentLostDaysMap[s.agent_name] || { count: 0, dates: [] }
      return {
        Agent: s.agent_name,
        'Total heures (mois)': formatHoursToHHMM(s.assigned_hours || 0),
        'Jours travailles': workedDays,
        'Jours off': offDays.join(', ') || '-',
        'Total jours off': offDays.length,
        'Jours perdus': `${lostInfo.count}${lostInfo.dates.length ? ` | ${lostInfo.dates.join(', ')}` : ''}`
      }
    })

    const buildTable = (rows) => {
      if (!rows || !rows.length) {
        return {
          head: [['Info']],
          body: [['Aucune donnee']]
        }
      }
      const headers = Object.keys(rows[0])
      const body = rows.map((row) => headers.map((h) => String(row[h] ?? '')))
      return {
        head: [headers],
        body
      }
    }

    const doc = new jsPDF({ orientation: 'landscape', unit: 'pt', format: 'a4' })
    const pageWidth = doc.internal.pageSize.getWidth()

    // 1) Planning Date / Agent
    doc.setFontSize(12)
    doc.text('Planning Date / Agent', 20, 24)
    const planningTable = buildTable(planningDateRows)
    autoTable(doc, {
      startY: 34,
      head: planningTable.head,
      body: planningTable.body,
      theme: 'grid',
      styles: { fontSize: 6, cellPadding: 2 },
      headStyles: { fillColor: [30, 64, 175] },
      margin: { left: 20, right: 20 }
    })

    // 2) Total heures par agent (mois planifie)
    doc.addPage('a4', 'landscape')
    doc.setFontSize(12)
    doc.text('Total heures par agent (mois planifie)', 20, 24)
    const summaryTable = buildTable(summaryRows)
    autoTable(doc, {
      startY: 34,
      head: summaryTable.head,
      body: summaryTable.body,
      theme: 'grid',
      styles: { fontSize: 8, cellPadding: 3 },
      headStyles: { fillColor: [124, 45, 18] },
      margin: { left: 20, right: 20 }
    })

    // 3) Matrice jour par jour (pages separees)
    dayGroupsMap.forEach((dayCols, dateStr) => {
      const weekMon = getMondayKey(dateStr)
      const weekCols = weekGroupsMap.get(weekMon) || []
      const weekDates = [...new Set(weekCols.map((c) => c.date))].sort()
      const weekStart = weekDates.length ? formatIsoDateToDdMm(weekDates[0]) : ''
      const weekEnd = weekDates.length ? formatIsoDateToDdMm(weekDates[weekDates.length - 1]) : ''
      const weekLabel = weekStart ? ` (Sem. ${weekStart}–${weekEnd})` : ''

      doc.addPage('a4', 'landscape')
      doc.setFontSize(11)
      doc.text(`Bloc 7 - ${formatIsoDateToDdMm(dateStr)}${weekLabel}`, 20, 24)
      const dayTable = buildTable(buildDayMatrixRows(dayCols))
      autoTable(doc, {
        startY: 34,
        head: dayTable.head,
        body: dayTable.body,
        theme: 'grid',
        styles: { fontSize: 7, cellPadding: 2.5 },
        headStyles: { fillColor: [15, 118, 110] },
        margin: { left: 20, right: 20 }
      })
    })

    doc.setFontSize(9)
    doc.text('WFM Planner Export', pageWidth - 120, doc.internal.pageSize.getHeight() - 12)
    doc.save('bloc7_planning_export.pdf')
    setError('')
  }

  return (
    <div className="app-shell">
      {/* Composant pour afficher la matrice planning (vue détaillée, réutilisable) */}
      {error ? <div className="error-box">{error}</div> : null}
      {generationStatus ? <div className="success-box">{generationStatus}</div> : null}

      <h1 className="step-title">1er étape Configuration des input</h1>

      <section className="grid two-cols">
        <article className="card">
          <h2>Parametres generaux</h2>
          <div className="triple-grid" style={{ gridTemplateColumns: 'repeat(4, minmax(0, 1fr))' }}>
            <div className="form-row compact">
              <label>Nombre pauses dejeuner simultanees autorises</label>
              <input type="number" value={maxLunchBreaks} onChange={(e) => setMaxLunchBreaks(e.target.value)} />
            </div>
            <div className="form-row compact">
              <label>Debut de semaine</label>
              <select value={weekStart} onChange={(e) => setWeekStart(e.target.value)}>
                <option>Monday</option>
                <option>Sunday</option>
              </select>
            </div>
            <div className="form-row compact">
              <label>Jour Off / semaine</label>
              <select value={offDaysPerWeek} onChange={(e) => setOffDaysPerWeek(e.target.value)}>
                <option value={1}>1 jour</option>
                <option value={2}>2 jours</option>
                <option value={3}>3 jours</option>
              </select>
            </div>
            <div className="form-row compact">
              <label>Jour exception</label>
              <select value={exceptionDayOfWeek} onChange={(e) => setExceptionDayOfWeek(Number(e.target.value))}>
                {fullDayNames.map((day, index) => (
                  <option key={day} value={index}>{day}</option>
                ))}
              </select>
              <input
                type="number"
                min="0"
                value={exceptionAgentCount}
                onChange={(e) => setExceptionAgentCount(e.target.value)}
                placeholder="Nombre agents"
              />
              <div className="inline-2">
                <input type="time" step={3600} value={exceptionStart} onChange={(e) => setExceptionStart(e.target.value)} />
                <input type="time" step={3600} value={exceptionEnd} onChange={(e) => setExceptionEnd(e.target.value)} />
              </div>
            </div>
          </div>
        </article>

        <article className="card">
          <h2>Horaires semaine</h2>
          <div className="week-grid">
            {dayNames.map((d, idx) => (
              <div className="day-cell" key={d}>
                <strong>{d}</strong>
                <input
                  type="time"
                  step={3600}
                  value={hourToTimeValue(dayHours[idx].start)}
                  onChange={(e) => updateDayHour(idx, 'start', timeValueToHour(e.target.value))}
                />
                <input
                  type="time"
                  step={3600}
                  value={hourToTimeValue(dayHours[idx].end)}
                  onChange={(e) => updateDayHour(idx, 'end', timeValueToHour(e.target.value))}
                />
              </div>
            ))}
          </div>
        </article>
      </section>

      <section className="grid three-cols block3-grid">
        <article className="card">
          <h2>Tasks</h2>
          <div className="form-row inline-2">
            <input value={taskName} onChange={(e) => setTaskName(e.target.value)} placeholder="Nom tache" />
            <button onClick={handleAddTask}>Ajouter</button>
          </div>
          <table className="mini-table">
            <thead>
              <tr>
                <th>Task</th>
                <th>Edit</th>
                <th>Suppr</th>
              </tr>
            </thead>
            <tbody>
              {tasks.map((t) => (
                <tr key={t.id}>
                  <td>
                    {editingTaskId === t.id ? (
                      <input
                        value={editingTaskName}
                        onChange={(e) => setEditingTaskName(e.target.value)}
                        placeholder="Nom tache"
                      />
                    ) : (
                      <span className="chip" style={{ background: colorFromTaskName(t.name) }}>
                        {displayTaskName(t.name)}
                      </span>
                    )}
                  </td>
                  <td>
                    {editingTaskId === t.id ? (
                      <div className="inline-2">
                        <button onClick={() => saveEditTask(t.id)}>Enregistrer</button>
                        <button onClick={cancelEditTask}>Annuler</button>
                      </div>
                    ) : (
                      <button onClick={() => startEditTask(t)}>Edit</button>
                    )}
                  </td>
                  <td>
                    <button
                      type="button"
                      className="icon-btn delete"
                      onClick={() => handleDeleteTask(t)}
                      aria-label={`Supprimer ${displayTaskName(t.name)}`}
                      title={`Supprimer ${displayTaskName(t.name)}`}
                    >
                      🗑
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </article>

        <article className="card">
          <h2>Agents + Skills</h2>
          <div className="form-row">
            <input value={agentName} onChange={(e) => setAgentName(e.target.value)} placeholder="Nom agent" />
          </div>
          <div className="skills-grid">
            {tasks.map((t) => (
              <label key={t.id}>
                <input
                  type="checkbox"
                  checked={selectedTaskIds.includes(t.id)}
                  onChange={(e) => {
                    if (e.target.checked) setSelectedTaskIds((prev) => [...prev, t.id])
                    else setSelectedTaskIds((prev) => prev.filter((x) => x !== t.id))
                  }}
                />
                {displayTaskName(t.name)}
              </label>
            ))}
          </div>
          <button onClick={handleAddAgent}>Ajouter agent</button>

          <table className="mini-table">
            <thead>
              <tr>
                <th>Agent</th>
                <th>Tasks</th>
                <th>Edit</th>
                <th>Suppr</th>
              </tr>
            </thead>
            <tbody>
              {visibleAgents.map((a) => (
                <tr key={a.id}>
                  <td>{a.name}</td>
                  <td>
                    {editingAgentId === a.id ? (
                      <div className="skills-grid">
                        {tasks.map((t) => (
                          <label key={`edit_${a.id}_${t.id}`}>
                            <input
                              type="checkbox"
                              checked={editingAgentTaskIds.includes(t.id)}
                              onChange={(e) => {
                                if (e.target.checked) {
                                  setEditingAgentTaskIds((prev) => [...new Set([...prev, t.id])])
                                } else {
                                  setEditingAgentTaskIds((prev) => prev.filter((x) => x !== t.id))
                                }
                              }}
                            />
                            {displayTaskName(t.name)}
                          </label>
                        ))}
                      </div>
                    ) : (
                      a.task_ids
                        .map((id) => displayTaskName(tasks.find((t) => t.id === id)?.name))
                        .filter(Boolean)
                        .join(' / ')
                    )}
                  </td>
                  <td>
                    {editingAgentId === a.id ? (
                      <div className="inline-2">
                        <button onClick={() => saveEditAgentTasks(a.id)}>Enregistrer</button>
                        <button onClick={cancelEditAgentTasks}>Annuler</button>
                      </div>
                    ) : (
                      <button onClick={() => startEditAgentTasks(a)}>Edit</button>
                    )}
                  </td>
                  <td>
                    <button
                      type="button"
                      className="icon-btn delete"
                      onClick={() => handleDeleteAgent(a)}
                      aria-label={`Supprimer ${a.name}`}
                      title={`Supprimer ${a.name}`}
                    >
                      🗑
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {agents.length > 5 ? (
            <button onClick={() => setShowAllAgents((prev) => !prev)}>
              {showAllAgents ? 'Voir moins' : `Voir plus (${agents.length - 5})`}
            </button>
          ) : null}
        </article>

      </section>

      <section className="card">
        <h2 className="block5-title">Objectifs mensuels</h2>
        <div className="block5-controls-row">
          <div className="form-row compact">
            <label htmlFor="absence-rate-input">Taux absentéisme (%)</label>
            <input
              id="absence-rate-input"
              type="number"
              min={0}
              max={99}
              step="0.1"
              value={absenceRate}
              onChange={(e) => setAbsenceRate(e.target.value)}
              title="Taux absentéisme (%)"
              placeholder="Ex: 8"
              style={{ width: 100 }}
            />
          </div>
          <div className="form-row compact">
            <label htmlFor="chat-line-cot-input">Chat + Ligne Cot</label>
            <input
              id="chat-line-cot-input"
              type="number"
              min={0}
              step="0.1"
              value={chatLineCot}
              onChange={(e) => setChatLineCot(e.target.value)}
              title="Chat + Ligne Cot"
              placeholder="Ex: 5"
              style={{ width: 100 }}
            />
          </div>
        </div>
        <div className="inline-3" style={{ marginBottom: 10 }}>
          <input
            type="file"
            accept=".csv,.xlsx"
            onChange={(e) => handleImportMonthlyHoursFile(e.target.files && e.target.files[0] ? e.target.files[0] : null)}
          />
          <p>Importer heures (.csv ou .xlsx)</p>
          <p>{hoursImportStatus}</p>
        </div>
        <div className="demand-wrap">
          <table className="demand-table objectives-table">
            <thead>
              <tr>
                <th>
                  <select value={month} onChange={(e) => setMonth(Number(e.target.value))}>
                    {monthOptions.map((m) => (
                      <option key={m.value} value={m.value}>
                        {m.label}
                      </option>
                    ))}
                  </select>
                </th>
                {visibleMonthDayIndexes.map((i) => (
                  <th key={`d_${i + 1}`}>{String(i + 1).padStart(2, '0')}/{String(month).padStart(2, '0')}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>Heures</td>
                {visibleMonthDayIndexes.map((i) => (
                  <td key={`h_${i + 1}`}>
                    <input
                      type="number"
                      min={0}
                      value={monthlyHoursInput[i]}
                      onChange={(e) => updateMonthlyHours(i, e.target.value)}
                    />
                  </td>
                ))}
              </tr>
              <tr>
                <td>Heures a planifier</td>
                {visibleMonthDayIndexes.map((i) => (
                  <td key={`hp_${i + 1}`}>
                    <input
                      type="number"
                      min={0}
                      value={monthlyHoursToPlan[i]}
                      readOnly
                    />
                  </td>
                ))}
              </tr>
            </tbody>
          </table>
        </div>
        <div className="form-row inline-2">
          <p>Total objectif journalier: {totalMonthHours}H</p>
          <p>Total heures a planifier: {Math.round(totalMonthHoursToPlan * 100) / 100}</p>
          <p>Total heures incluant absence: {Math.round(totalMonthHoursIncludingAbsence * 100) / 100}</p>
          <p>Total interactions saisies: {totalMonthInteractions}</p>
        </div>
      </section>

      <h1 className="step-title">2em étape Planning mensuel</h1>

      <section className="cta-row">
        <div>
          <button className="btn-generate" onClick={handleGeneratePlan} disabled={loadingPlan}>
            {loadingPlan ? 'Generation...' : 'Generer planning mensuel'}
          </button>
          {monthlyAjaxMessage ? <div className="success-box" style={{ marginTop: 10 }}>{monthlyAjaxMessage}</div> : null}
        </div>
      </section>

      <section className="card">
        <div className="bloc7-header-row">
          <div className="inline-2">
            <button type="button" onClick={handleExportBloc7Excel}>Export Excel</button>
            <button type="button" onClick={handleExportBloc7Pdf}>Export PDF</button>
          </div>
          <h2>Planning mensuel ("{monthOptions.find(m => m.value === month)?.label || ''}")</h2>
          <div className="bloc7-total-hours-value">
            <span>Total objectif journalier :</span>
            <strong>{planningDateAgentRows.reduce((acc, r) => acc + Math.floor(Number(r.objective || 0)), 0)}H</strong>
          </div>
          <div className="bloc7-total-hours-value">
            <span>Total heures planifiées :</span>
            <strong>{hasMonthlyPlanningRows || plan ? `${displayedPlannedHours}H` : '--'}</strong>
          </div>
        </div>
        {!hasMonthlyPlanningRows && !plan ? (
          <p>Aucun planning genere.</p>
        ) : (
          <>
            {hasMonthlyPlanningRows ? (
              <div style={{ marginTop: 18 }}>
                <strong className="planning-table-title">Planning Date / Agent ("{monthOptions.find(m => m.value === month)?.label || ''}")</strong>
                <div className="planning-table-scroll" style={{ marginTop: 8 }}>
                  <table className="demand-table planning-by-date-table planning-by-date-table--month-result">
                    <thead className="planning-table-header">
                      <tr>
                        <th>Date</th>
                        {planningTableAgentNames.map((agentName) => (
                          <th
                            key={`head_agent_${agentName}`}
                            className={isReinforcementAgentName(agentName) ? 'planning-yellow-cell' : ''}
                          >
                            {displayAgentName(agentName)}
                          </th>
                        ))}
                        <th className="planning-blue-cell">ETP</th>
                        <th className="planning-blue-cell">Heures à planifier</th>
                        <th className="planning-blue-cell">Heures requises</th>
                        <th className="planning-blue-cell">Chat + Ligne Cot</th>
                        <th className="planning-blue-cell">Heures réelles</th>
                        <th className="planning-blue-cell">Agent Planifier</th>
                      </tr>
                    </thead>
                    <tbody>
                      {planningDateAgentRows.map((row) => {
                        const isSundayRow = isSundayIsoDate(row.date)
                        const weeklyTotals = weeklyTotalsBySundayDate[row.date] || null
                        return (
                        <React.Fragment key={`planning_row_group_${row.date}`}>
                          <tr className={isSundayRow ? 'planning-sunday-row' : ''}>
                            <td className={isSundayRow ? 'planning-sunday-date-cell' : ''}><strong>{formatIsoDateToDdMm(row.date)}</strong></td>
                            {planningTableAgentNames.map((agentName) => {
                              const worked = Number(row.perAgent?.[agentName] || 0)
                              const isRenfort = isReinforcementAgentName(agentName)
                              const sundayClassName = isSundayRow ? ' planning-sunday-cell' : ''
                              return (
                                <td
                                  key={`planning_cell_${row.date}_${agentName}`}
                                  className={
                                    isRenfort
                                      ? `${worked > 0 ? 'planning-yellow-cell planning-hours-cell' : 'planning-yellow-cell planning-off-cell'}${sundayClassName}`
                                      : `${worked > 0 ? 'planning-hours-cell' : 'planning-off-cell'}${sundayClassName}`
                                  }
                                  onContextMenu={(e) => {
                                    openCellContextMenu(e, {
                                      menuType: 'planning',
                                      targetAgent: agentName,
                                      targetDate: row.date,
                                      currentHours: worked,
                                      isOffCell: worked <= 0
                                    })
                                  }}
                                  onMouseDown={(e) => {
                                    handleRightMouseDownContextMenu(e, {
                                      menuType: 'planning',
                                      targetAgent: agentName,
                                      targetDate: row.date,
                                      currentHours: worked,
                                      isOffCell: worked <= 0
                                    })
                                  }}
                                >
                                  {worked > 0 ? `${worked}h` : 'OFF'}
                                </td>
                              )
                            })}
                            <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{typeof row.etp === 'number' ? row.etp : ''}</td>
                            <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Math.floor(Number(row.objective || 0))}H</td>
                            <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(row.requiredHours || 0)}h</td>
                            <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(safeChatLineCot || 0)}</td>
                            <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(row.generatedTotal || 0)}h</td>
                            <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(row.activeAgents || 0)}</td>
                          </tr>
                          {weeklyTotals ? (
                            <tr className="planning-week-total-row">
                              <td className="planning-footer-label"><strong>Total semaine</strong></td>
                              {planningTableAgentNames.map((agentName) => (
                                <td key={`week_total_${row.date}_${agentName}`} className="planning-hours-cell">
                                  <strong>{Number(weeklyTotals?.[agentName] || 0)}h</strong>
                                </td>
                              ))}
                              <td className="planning-summary-cell planning-blue-cell"></td>
                              <td className="planning-summary-cell planning-blue-cell"></td>
                              <td className="planning-summary-cell planning-blue-cell"></td>
                              <td className="planning-summary-cell planning-blue-cell"></td>
                              <td className="planning-summary-cell planning-blue-cell"></td>
                              <td className="planning-summary-cell planning-blue-cell"></td>
                            </tr>
                          ) : null}
                        </React.Fragment>
                        )
                      })}
                    </tbody>
                    <tfoot>
                      <tr className="planning-month-total-row" style={{ background: '#f1f5f9', fontWeight: 700 }}>
                        <td className="planning-footer-label"><strong>Total du mois</strong></td>
                        {planningTableAgentNames.map((agentName) => {
                          const totalHoursByAgent = planningDateAgentRows.reduce(
                            (acc, r) => acc + Number(r?.perAgent?.[agentName] || 0),
                            0
                          )
                          return (
                            <td key={`footer_agent_${agentName}`} className="planning-hours-cell">
                              <strong>{totalHoursByAgent}h</strong>
                            </td>
                          )
                        })}
                        <td className="planning-summary-cell planning-blue-cell">
                          <strong>{planningDateAgentRows.reduce((acc, r) => acc + (typeof r.etp === 'number' ? r.etp : 0), 0)}</strong>
                        </td>
                        <td className="planning-summary-cell planning-blue-cell">
                          <strong>{planningDateAgentRows.reduce((acc, r) => acc + Math.floor(Number(r.objective || 0)), 0)}H</strong>
                        </td>
                        <td className="planning-summary-cell planning-blue-cell">
                          <strong>{planningDateAgentRows.reduce((acc, r) => acc + Number(r.requiredHours || 0), 0)}h</strong>
                        </td>
                        <td className="planning-summary-cell planning-blue-cell">
                          <strong>{Math.round(planningDateAgentRows.length * Number(safeChatLineCot || 0) * 100) / 100}</strong>
                        </td>
                        <td className="planning-summary-cell planning-blue-cell">
                          <strong>{planningDateAgentRows.reduce((acc, r) => acc + Number(r.generatedTotal || 0), 0)}h</strong>
                        </td>
                        <td className="planning-summary-cell planning-blue-cell"></td>
                      </tr>
                      <tr className="planning-month-off-row" style={{ background: '#fff1f2', fontWeight: 700 }}>
                        <td className="planning-footer-label"><strong>Total OFF</strong></td>
                        {planningTableAgentNames.map((agentName) => {
                          const offDaysByAgent = planningDateAgentRows.reduce(
                            (acc, r) => acc + (Number(r?.perAgent?.[agentName] || 0) > 0 ? 0 : 1),
                            0
                          )
                          return (
                            <td key={`footer_off_${agentName}`} className="planning-off-cell">
                              <strong>{offDaysByAgent}</strong>
                            </td>
                          )
                        })}
                        <td className="planning-summary-cell planning-blue-cell"></td>
                        <td className="planning-summary-cell planning-blue-cell"></td>
                        <td className="planning-summary-cell planning-blue-cell"></td>
                        <td className="planning-summary-cell planning-blue-cell"></td>
                        <td className="planning-summary-cell planning-blue-cell"></td>
                        <td className="planning-summary-cell planning-blue-cell"></td>
                      </tr>
                    </tfoot>
                  </table>
                </div>
                {renderPlanningTableContextMenu()}
              </div>
            ) : null}

            <section className="card" style={{ marginTop: 16 }}>
              <div className="conditions-box">
                <h3 style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  Verificateur des conditions
                  <button
                    type="button"
                    title={conditionsVisible ? 'Masquer' : 'Afficher'}
                    onClick={() => setConditionsVisible((v) => !v)}
                    style={{ background: 'none', border: 'none', cursor: 'pointer', fontSize: 18, lineHeight: 1, padding: '0 2px' }}
                  >
                    {conditionsVisible ? '🙈' : '👁️'}
                  </button>
                </h3>
                {conditionsVisible && (
                  <>
                  <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c1)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c1: e.target.checked }))}
                  />
                  C1 : Couverture prioritaire et continue sur 08h00-20h00, sans creneau non couvert, blocs A 08h00-12h00, B 11h00-15h00, C 16h00-20h00, D 12h00-17h00, E 13h00-17h00, F 14h00-18h00, G 09h00-13h00.
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c2)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c2: e.target.checked }))}
                  />
                  C2 : Exactement 2 jours OFF par semaine et par agent (ni plus ni moins, max 5 jours travailles).
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c3)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c3: e.target.checked }))}
                  />
                  C3 : Tous les dimanches, strictement (non negociable) 3 agents travaillent en continu (5h par agent) de 08h00 a 13h00, sans pause.
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c4)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c4: e.target.checked }))}
                  />
                  C4 : Force le respect des Total min agents par heure de Bloc 6.
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c5)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c5: e.target.checked }))}
                  />
                  C5 : Shift continu sans heure vide, 4H attachees minimum, cible moyenne 8H attachees par jour.
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c6)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c6: e.target.checked }))}
                  />
                  C6 : Max 6h consecutives sans pause; pause 1h seulement sur 11h00-12h00, 12h00-13h00, 14h00-15h00, 15h00-16h00, pause inseree dans un bloc continu. Une seule pause par jour pour chaque agent, max 4 pauses dejeuner simultanees.
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c7)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c7: e.target.checked }))}
                  />
                  C7 : Respect strict des objectifs journaliers Bloc 5 avec marge 10% et activer des renforts si imperativement l objectif journalier depasse 120H, limite a 4 agents max. Plafonner les renforts a 10 jours/mois maximum. Ajout 1 ou 2 heure supplementaire au shift continu de C5 pour atteindre objectif journalier.
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(planningConditions.c8)}
                    onChange={(e) => setPlanningConditions((prev) => ({ ...prev, c8: e.target.checked }))}
                  />
                  C8 : Mode ETP/capacite quotidienne : la cible quotidienne est interpretee en nombre d'agents requis.
                </label>
                  </>
                )}
              </div>
            </section>

            <section className="card" style={{ marginTop: 16 }}>
              <h2 style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                Repartition des taches par heure
                <button
                  type="button"
                  title={bloc6Visible ? 'Masquer' : 'Afficher'}
                  onClick={() => setBloc6Visible((v) => !v)}
                  style={{ background: 'none', border: 'none', cursor: 'pointer', fontSize: 18, lineHeight: 1, padding: '0 2px' }}
                >
                  {bloc6Visible ? '🙈' : '👁️'}
                </button>
              </h2>
              <div style={{ display: bloc6Visible ? undefined : 'none' }}>
              <div className="date-filter-row bloc6-date-filter-row">
                {bloc6MonthDates.map((dateValue) => {
                  const dayLabel = String(dateValue).slice(-2)
                  const activeAgents = Number(planningDateAgentRows.find((row) => row.date === dateValue)?.activeAgents || 0)
                  return (
                    <button
                      key={dateValue}
                      type="button"
                      onClick={() => selectBloc6Date(dateValue)}
                      className={selectedBloc6Date === dateValue ? 'date-filter-btn active' : 'date-filter-btn'}
                      title={`${formatIsoDateToDdMm(dateValue)} | Agent Planifier: ${activeAgents}`}
                    >
                      {dayLabel}
                    </button>
                  )
                })}
              </div>
              <div className="tabs">
                {bloc6DayIndexes.map((idx) => (
                  <button
                    key={dayNames[idx]}
                    className={idx === activeDemandDay ? 'active' : ''}
                    onClick={() => {
                      setActiveDemandDay(idx)
                      const nextDate = findFirstBloc6DateForDay(idx)
                      if (nextDate) setSelectedBloc6Date(nextDate)
                    }}
                  >
                    {dayNames[idx]}
                  </button>
                ))}
              </div>
              <div className="bloc6-import-row">
                <label htmlFor="bloc6-min-agents-import">Import Excel pourcentage /Task</label>
                <input
                  id="bloc6-min-agents-import"
                  type="file"
                  accept=".xlsx,.xls"
                  onChange={(e) => {
                    const file = e.target.files && e.target.files[0] ? e.target.files[0] : null
                    handleImportMinAgentsFile(file)
                    e.target.value = ''
                  }}
                  title="Importer un fichier Excel pour remplir les Nb min du jour actif"
                />
                <p>
                  Format attendu: 1ere ligne = heures, 1ere colonne = task, cellules = pourcentage task par heure (lundi a samedi)
                </p>
              </div>
              {minAgentsImportStatus ? <p className="bloc6-import-status">{minAgentsImportStatus}</p> : null}
              <div className="inline-3" style={{ marginBottom: 10 }}>
                <button onClick={handleApplyHourModel}>Appliquer modele</button>
                <p>
                  {savedHourModel
                    ? `Modele horaire actif: ${savedHourModel.sourceDayLabel} ${savedHourModel.sourceHourLabel} (applique selon jours/heures coches)`
                    : 'Aucun modele horaire enregistre'}
                </p>
              </div>
              <div className="model-select-row" style={{ marginBottom: 10 }}>
                <strong>Selection jours</strong>
                <div className="model-select-options">
                  {bloc6DayIndexes.map((idx) => (
                    <label key={`model_day_${idx}`}>
                      <input
                        type="checkbox"
                        checked={Boolean(hourModelTargetDays[idx])}
                        onChange={(e) => {
                          const checked = e.target.checked
                          setHourModelTargetDays((prev) => ({ ...prev, [idx]: checked }))
                        }}
                      />
                      {dayNames[idx]}
                    </label>
                  ))}
                </div>
              </div>
              <div className="model-select-row" style={{ marginBottom: 10 }}>
                <strong>Selection heures</strong>
                <div className="model-select-options">
                  {modelTargetHourOptions.map((h) => (
                    <label key={`model_hour_${h}`}>
                      <input
                        type="checkbox"
                        checked={Boolean(hourModelTargetHours[String(h)])}
                        onChange={(e) => {
                          const checked = e.target.checked
                          setHourModelTargetHours((prev) => ({ ...prev, [String(h)]: checked }))
                        }}
                      />
                      {toHourLabel(h)}
                    </label>
                  ))}
                </div>
              </div>
              <p style={{ marginBottom: 8, color: '#334155', fontSize: 12 }}>
                Jour filtre: <strong>{selectedBloc6Date ? `${formatIsoDateToDdMm(selectedBloc6Date)} (${fullDayNames[bloc6SelectedDayIndex] || ''})` : '--'}</strong>. Agent Planifier Bloc 7: <strong>{Number(selectedBloc6PlanningRow?.activeAgents || 0)}</strong>. Champs par cellule: <strong>%</strong> = pourcentage task importe/saisi, <strong>Nb min</strong> = calcule automatiquement.
              </p>
              <div className="demand-wrap">
                <table className="demand-table">
                  <thead>
                    <tr>
                      <th>Task</th>
                      {currentHours.map((h) => (
                        <th key={h}>
                          <div style={{ display: 'grid', gap: 4, justifyItems: 'center' }}>
                            <span>{toHourLabel(h)}</span>
                            <button type="button" onClick={() => handleAddHourModel(h)} style={{ fontSize: 11, padding: '4px 6px' }}>
                              Ajout modele
                            </button>
                          </div>
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    <tr className="bloc6-global-hour-row">
                      <td className="bloc6-row-label"><strong>Globale/H</strong></td>
                      {currentHours.map((h) => (
                        <td key={`global_pct_${h}`} className="bloc6-global-hour-cell">
                          <div style={{ display: 'grid', gap: 4 }}>
                            <div className="bloc6-percent-input-wrap">
                              <input
                                type="number"
                                min={0}
                                max={100}
                                value={getGlobalHourPercent(selectedBloc6Date, h)}
                                onChange={(e) => setGlobalHourPercent(selectedBloc6Date, h, e.target.value)}
                                title="Pourcentage global / heure"
                              />
                              <span className="bloc6-percent-suffix">%</span>
                            </div>
                          </div>
                        </td>
                      ))}
                    </tr>
                    <tr className="bloc6-required-agents-row">
                      <td className="bloc6-row-label"><strong>Agent requis/H</strong></td>
                      {currentHours.map((h) => (
                        <td key={`required_agents_${h}`} className="bloc6-required-agents-cell" style={{ textAlign: 'center' }}>
                          <strong>{getRequiredAgentsForDateHour(selectedBloc6Date, h)}</strong>
                        </td>
                      ))}
                    </tr>
                    {sortTasksByOrder(tasks).map((t) => (
                      <tr key={t.id}>
                        <td>{displayTaskName(t.name)}</td>
                        {currentHours.map((h) => (
                          <td key={`${t.id}_${h}`}>
                            <div style={{ display: 'grid', gap: 4 }}>
                              <div className="bloc6-percent-input-wrap">
                                <input
                                  type="number"
                                  min={0}
                                  max={100}
                                  value={getDemand(t.id, bloc6SelectedDayIndex, h)}
                                  onChange={(e) => setDemand(t.id, bloc6SelectedDayIndex, h, e.target.value)}
                                  title="Pourcentage (%)"
                                />
                                <span className="bloc6-percent-suffix">%</span>
                              </div>
                              <div className="bloc6-min-inline" title="Minimum agents calcule">
                                <span className="bloc6-min-inline-label">Nb min</span>
                                <span className="bloc6-min-value">{getComputedTaskMinAgents(t.id, selectedBloc6Date, h)}</span>
                              </div>
                            </div>
                          </td>
                        ))}
                      </tr>
                    ))}
                    <tr>
                      <td><strong>Total min agents</strong></td>
                      {currentHours.map((h) => (
                        <td key={`total_min_${h}`}>
                          <strong>{totalMinAgentsByHour[h] || 0}</strong>
                        </td>
                      ))}
                    </tr>
                  </tbody>
                </table>
              </div>
              </div>
            </section>

            <h1 className="step-title">3em étape Planning journalier</h1>

            <div className="daily-generation-panel">
              <div style={{ marginTop: 16, marginBottom: 12, display: 'flex', justifyContent: 'flex-start' }}>
                <button className="btn-generate" onClick={handleGenerateDailyPlan} disabled={loadingPlan}>
                  {loadingPlan ? 'Generation...' : 'Generer planning journalier'}
                </button>
              </div>
              <div className="generation-log-box">
                <h3>Journal generation journaliere</h3>
                <div className="demand-wrap">
                  <table className="demand-table generation-log-table">
                    <thead>
                      <tr>
                        <th>Heure clic</th>
                        <th>Duree</th>
                        <th>Etat</th>
                        <th>Code Axios</th>
                        <th>HTTP</th>
                        <th>Detail</th>
                      </tr>
                    </thead>
                    <tbody>
                      {dailyGenerationLogRows.map((entry) => (
                        <tr key={entry.rowKey}>
                          <td>{formatClickTime(entry.clickedAtMs)}</td>
                          <td>{formatDurationMs(
                            entry.durationMs ?? (entry.status === 'pending' ? generationNowMs - Number(entry.clickedAtMs) : null)
                          )}</td>
                          <td>{entry.status}</td>
                          <td>{entry.axiosCode || '-'}</td>
                          <td>{entry.httpStatus || '-'}</td>
                          <td>{entry.detail || '-'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>

            {plan?.schedule?.length ? (
            <div>
              <h2 className="daily-matrix-title">Planning journalier</h2>
            <div className="demand-wrap">
              {/* Date filter buttons */}
              <div className="date-filter-row">
                <button
                  onClick={() => setMatrixFilterDate(null)}
                  className={matrixFilterDate === null ? 'date-filter-btn active' : 'date-filter-btn'}
                  title="Afficher tous les jours"
                >
                  Tous
                </button>
                {matrixFilterOptions.map((option) => (
                  <button
                    key={option.target}
                    onClick={() => setMatrixFilterDate(option.target)}
                    className={matrixFilterDate === option.target ? 'date-filter-btn active' : 'date-filter-btn'}
                    title={`ETP ${option.label}/${String(month).padStart(2, '0')}: ${Math.round((((Number(etpDailyHoursSource[Number(option.label) - 1]) || 0) / 8) || 0) * 100) / 100}`}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
              {matrixFilterDate && selectedMatrixPlanningRow ? (
                <div
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    gap: 12,
                    marginBottom: 12,
                    padding: 12,
                    borderRadius: 12,
                    background: '#eef6ff',
                    border: '1px solid #bfdbfe'
                  }}
                >
                  <div><strong>Jour:</strong> {formatIsoDateToDdMm(selectedMatrixPlanningRow.date)}</div>
                  <div><strong>Heures reelles:</strong> {Number(selectedMatrixPlanningRow.generatedTotal || 0)}H</div>
                  <div><strong>Agent Planifier:</strong> {Number(selectedMatrixPlanningRow.activeAgents || 0)}</div>
                  <div><strong>Total min agents Bloc 6:</strong> {Number(selectedMatrixRequiredTotal || 0)}</div>
                  <div><strong>Total agent/Heure matrice:</strong> {Number(totalAgentHoursCurrentView || 0)}H</div>
                </div>
              ) : null}
              <table className="demand-table">
                <thead>
                  <tr>
                    <th>Agent</th>
                    {filteredMatrixColumns.map((c) => {
                      const [d, h] = c.split('_')
                      const sampleSlot = plan.schedule.find((x) => x.date === d && Number(x.hour) === Number(h))
                      return (
                        <th key={c}>
                          {getSlotTimeLabel(sampleSlot)}
                        </th>
                      )
                    })}
                    <th>Total heures</th>
                  </tr>
                </thead>
                <tbody>
                  {orderedMatrixAgents.map((agent) => (
                    <tr key={agent}>
                      <td>{displayAgentName(agent)}</td>
                      {filteredMatrixColumns.map((c) => {
                        const [targetDate, targetHourRaw] = c.split('_')
                        const targetHour = Number(targetHourRaw)
                        const agentSlots = scheduleMatrix[agent] || {}
                        const cellSlots = agentSlots[c] || []
                        const isOffForSelectedDay = Boolean(matrixFilterDate) && filteredMatrixColumns.every(
                          (col) => !(agentSlots[col] && agentSlots[col].length)
                        )
                        const primarySlot = cellSlots[0]
                        const workSlots = cellSlots.filter((slot) => slot?.slot_type === 'work')
                        const singleWorkSlot = workSlots.length === 1 ? workSlots[0] : null
                        const singleDraggableSlot = cellSlots.length === 1 ? cellSlots[0] : null
                        const cellDisplay = buildMatrixCellDisplay(cellSlots)
                        const isConflictCell = cellDisplay.hasConflict
                        const hasBreak = cellDisplay.hasBreak
                        const bg = isOffForSelectedDay
                          ? '#e5e7eb'
                          : cellDisplay.background || (primarySlot?.task_name ? colorFromTaskName(primarySlot.task_name) : '#bfdbfe')
                        const cellLabel = isOffForSelectedDay
                          ? 'OFF'
                          : cellDisplay.label
                        const isSingleEditableSlot = !isOffForSelectedDay && !isConflictCell && Boolean(singleWorkSlot?.id)
                        const isSingleDraggableSlot = !isOffForSelectedDay && !isConflictCell && Boolean(singleDraggableSlot?.id)
                        return (
                          <td
                            key={`${agent}_${c}`}
                            style={{ background: bg || '#bfdbfe', cursor: isSingleDraggableSlot ? 'grab' : 'default' }}
                            onClick={() => {
                              if (isSingleEditableSlot) handleCellEdit(singleWorkSlot)
                            }}
                            draggable={Boolean(isSingleDraggableSlot && singleDraggableSlot?.id)}
                            onDragStart={(e) => {
                              if (!isSingleDraggableSlot || !singleDraggableSlot?.id) return
                              setDragEntryId(singleDraggableSlot.id)
                              e.dataTransfer.effectAllowed = 'move'
                              e.dataTransfer.setData('text/plain', String(singleDraggableSlot.id))
                            }}
                            onDragOver={(e) => {
                              e.preventDefault()
                            }}
                            onDrop={(e) => {
                              e.preventDefault()
                              const sourceIdFromEvent = Number(e.dataTransfer.getData('text/plain')) || null
                              handleDropOnCell(
                                {
                                  targetEntryId: singleDraggableSlot?.id || null,
                                  targetSlotsCount: cellSlots.length,
                                  agent_name: agent,
                                  date: targetDate,
                                  hour: targetHour
                                },
                                sourceIdFromEvent
                              )
                            }}
                            onContextMenu={(e) => {
                              if (isConflictCell) {
                                setCellContextMenu(null)
                                return
                              }
                              openCellContextMenu(e, {
                                menuType: 'matrix',
                                cellSlots,
                                targetAgent: agent,
                                targetDate,
                                targetHour,
                                isOffForSelectedDay
                              })
                            }}
                            onMouseDown={(e) => {
                              if (isConflictCell) {
                                setCellContextMenu(null)
                                return
                              }
                              handleRightMouseDownContextMenu(e, {
                                menuType: 'matrix',
                                cellSlots,
                                targetAgent: agent,
                                targetDate,
                                targetHour,
                                isOffForSelectedDay
                              })
                            }}
                          >
                            <div className="matrix-cell">
                              <span>{cellLabel}</span>
                            </div>
                          </td>
                        )
                      })}
                      <td>{formatHoursToHHMM(agentTotalHoursByView[agent] || 0)}</td>
                    </tr>
                  ))}
                  <tr>
                    <td><strong>Somme total heures</strong></td>
                    {filteredMatrixColumns.map((c) => (
                      <td key={`sum_blank_${c}`}></td>
                    ))}
                    <td><strong>{formatHoursToHHMM(totalAgentHoursCurrentView)}</strong></td>
                  </tr>
                  <tr>
                    <td><strong>Total agent/Heure</strong></td>
                    {filteredMatrixColumns.map((colKey) => {
                      const agentCountForHour = orderedMatrixAgents.filter((agent) => {
                        const agentSlots = scheduleMatrix[agent] || {}
                        const cellSlots = agentSlots[colKey] || []
                        return cellSlots.some((slot) => slot?.slot_type === 'work')
                      }).length
                      return (
                        <td key={`agent_count_${colKey}`} style={{ textAlign: 'center' }}>
                          <strong>{agentCountForHour}</strong>
                        </td>
                      )
                    })}
                    <td><strong>{filteredMatrixColumns.reduce((sum, colKey) => {
                      const count = orderedMatrixAgents.filter((agent) => {
                        const agentSlots = scheduleMatrix[agent] || {}
                        const cellSlots = agentSlots[colKey] || []
                        return cellSlots.some((slot) => slot?.slot_type === 'work')
                      }).length
                      return sum + count
                    }, 0)}</strong></td>
                  </tr>
                  <tr className="matrix-required-agents-row">
                    <td colSpan={filteredMatrixColumns.length + 2} style={{ display: 'none' }}></td>
                  </tr>
                </tbody>
              </table>

            </div>
            </div>
            ) : null}

            {renderMatrixContextMenu()}

            {effectiveMonthlySummary.length ? (
              <div style={{ marginTop: 24 }}>
                <strong>Total heures par agent ("{monthOptions.find(m => m.value === month)?.label || ''}"):</strong>
                <table className="demand-table" style={{ marginTop: 8 }}>
                  <thead>
                    <tr>
                      <th>Agent</th>
                      <th>Total heures (mois)</th>
                      <th>Jours travailles</th>
                      <th>Jours off</th>
                      <th>Total jours off</th>
                      <th>Jours perdus</th>
                    </tr>
                  </thead>
                  <tbody>
                    {effectiveMonthlySummary.map((s) => {
                      const lostInfo = agentLostDaysMap[s.agent_name] || { count: 0, dates: [] }
                      return (
                        <tr key={`month_total_${s.agent_name}`}>
                          <td>{displayAgentName(s.agent_name)}</td>
                          <td>{formatHoursToHHMM(s.assigned_hours || 0)}</td>
                          <td>{effectiveAgentWorkedDays[s.agent_name] || 0}</td>
                          <td>{(effectiveAgentOffDaysMap[s.agent_name] || []).join(', ') || '-'}</td>
                          <td>{(effectiveAgentOffDaysMap[s.agent_name] || []).length}</td>
                          <td>
                            <span className="lost-days-total">{lostInfo.count}</span>
                            {lostInfo.dates.length ? ` | ${lostInfo.dates.join(', ')}` : ''}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            ) : null}
          </>
        )}
      </section>

    </div>
  )
}

// Composant pour afficher la matrice planning (vue détaillée, réutilisable)
function PlanningMatrixView({ plan, year, month, allAgentNames, readOnly, chatLineCot = 0 }) {
  // S’assurer que monthOptions est accessible
  const monthOptions = [
    { value: 1, label: 'Janvier' },
    { value: 2, label: 'Fevrier' },
    { value: 3, label: 'Mars' },
    { value: 4, label: 'Avril' },
    { value: 5, label: 'Mai' },
    { value: 6, label: 'Juin' },
    { value: 7, label: 'Juillet' },
    { value: 8, label: 'Aout' },
    { value: 9, label: 'Septembre' },
    { value: 10, label: 'Octobre' },
    { value: 11, label: 'Novembre' },
    { value: 12, label: 'Decembre' }
  ];
  if (!plan?.schedule?.length) return <div>Aucun planning à afficher.</div>;
  const planningTableAgentNames = getPlanningColumnAgentNames(allAgentNames);
  // Générer les lignes comme dans planningDateAgentRows
  const daysInMonth = new Date(Number(year), Number(month), 0).getDate();
  const dateKeys = Array.from({ length: daysInMonth }, (_, idx) => {
    const day = idx + 1;
    return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
  });
  const workHoursByDateAgent = {};
  (plan.schedule || []).forEach((slot) => {
    if (slot?.slot_type !== 'work') return;
    const dateValue = String(slot?.date || '');
    const agentName = displayAgentName(String(slot?.agent_name || ''));
    if (!dateValue || !agentName) return;
    if (!workHoursByDateAgent[dateValue]) workHoursByDateAgent[dateValue] = {};
    workHoursByDateAgent[dateValue][agentName] = (workHoursByDateAgent[dateValue][agentName] || 0) + 1;
  });
  const dailyRequired = Array.isArray(plan?.config_snapshot?.daily_required_hours)
    ? plan.config_snapshot.daily_required_hours.map((v) => Number(v) || 0)
    : [];
  const planningRows = dateKeys.map((dateValue, index) => {
    const perAgent = {};
    let generatedTotal = 0;
    let activeAgents = 0;
    planningTableAgentNames.forEach((agentName) => {
      const worked = Number(workHoursByDateAgent?.[dateValue]?.[agentName] || 0);
      perAgent[agentName] = worked;
      generatedTotal += worked;
      if (worked > 0) activeAgents += 1;
    });
    return {
      date: dateValue,
      requiredHours: Number(dailyRequired[index] || 0),
      objective: Number(dailyRequired[index] || 0),
      etp: Math.round(Number(dailyRequired[index] || 0) / 8),
      generatedTotal,
      activeAgents,
      perAgent
    };
  });
  const weeklyTotalsBySundayDate = buildWeeklyTotalsAfterSundays(planningRows, planningTableAgentNames)
  return (
    <div style={{ marginTop: 18 }}>
      <strong className="planning-table-title">Planning Date / Agent ("{monthOptions.find(m => m.value === month)?.label || ''}")</strong>
      <div className="planning-table-scroll" style={{ marginTop: 8 }}>
        <table className="demand-table planning-by-date-table planning-by-date-table--month-result">
          <thead className="planning-table-header">
            <tr>
              <th>Date</th>
              {planningTableAgentNames.map((agentName) => (
                <th key={`head_agent_${agentName}`}
                  className={isReinforcementAgentName(agentName) ? 'planning-yellow-cell' : ''}
                >{displayAgentName(agentName)}</th>
              ))}
              <th className="planning-blue-cell">ETP</th>
              <th className="planning-blue-cell">Heures à planifier</th>
              <th className="planning-blue-cell">Heures requises</th>
              <th className="planning-blue-cell">Chat + Ligne Cot</th>
              <th className="planning-blue-cell">Heures réelles</th>
              <th className="planning-blue-cell">Agent Planifier</th>
            </tr>
          </thead>
          <tbody>
            {planningRows.map((row) => {
              const isSundayRow = isSundayIsoDate(row.date)
              const weeklyTotals = weeklyTotalsBySundayDate[row.date] || null
              return (
              <React.Fragment key={`planning_row_group_${row.date}`}>
                <tr className={isSundayRow ? 'planning-sunday-row' : ''}>
                  <td className={isSundayRow ? 'planning-sunday-date-cell' : ''}><strong>{row.date.slice(8, 10)}/{row.date.slice(5, 7)}</strong></td>
                  {planningTableAgentNames.map((agentName) => {
                    const worked = Number(row.perAgent?.[agentName] || 0)
                    const isRenfort = isReinforcementAgentName(agentName)
                    const sundayClassName = isSundayRow ? ' planning-sunday-cell' : ''
                    return (
                      <td
                        key={`planning_cell_${row.date}_${agentName}`}
                        className={
                          isRenfort
                            ? `${worked > 0 ? 'planning-yellow-cell planning-hours-cell' : 'planning-yellow-cell planning-off-cell'}${sundayClassName}`
                            : `${worked > 0 ? 'planning-hours-cell' : 'planning-off-cell'}${sundayClassName}`
                        }
                        onContextMenu={(e) => {
                          openCellContextMenu(e, {
                            menuType: 'planning',
                            targetAgent: agentName,
                            targetDate: row.date,
                            currentHours: worked,
                            isOffCell: worked <= 0
                          })
                        }}
                        onMouseDown={(e) => {
                          handleRightMouseDownContextMenu(e, {
                            menuType: 'planning',
                            targetAgent: agentName,
                            targetDate: row.date,
                            currentHours: worked,
                            isOffCell: worked <= 0
                          })
                        }}
                      >
                        {worked > 0 ? `${worked}h` : 'OFF'}
                      </td>
                    )
                  })}
                  <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{typeof row.etp === 'number' ? row.etp : ''}</td>
                  <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Math.floor(Number(row.objective || 0))}H</td>
                  <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(row.requiredHours || 0)}h</td>
                  <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(chatLineCot || 0)}</td>
                  <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(row.generatedTotal || 0)}h</td>
                  <td className={`planning-summary-cell planning-blue-cell${isSundayRow ? ' planning-sunday-cell' : ''}`}>{Number(row.activeAgents || 0)}</td>
                </tr>
                {weeklyTotals ? (
                  <tr className="planning-week-total-row">
                    <td className="planning-footer-label"><strong>Total semaine</strong></td>
                    {planningTableAgentNames.map((agentName) => (
                      <td key={`week_total_${row.date}_${agentName}`} className="planning-hours-cell">
                        <strong>{Number(weeklyTotals?.[agentName] || 0)}h</strong>
                      </td>
                    ))}
                    <td className="planning-summary-cell planning-blue-cell"></td>
                    <td className="planning-summary-cell planning-blue-cell"></td>
                    <td className="planning-summary-cell planning-blue-cell"></td>
                    <td className="planning-summary-cell planning-blue-cell"></td>
                    <td className="planning-summary-cell planning-blue-cell"></td>
                    <td className="planning-summary-cell planning-blue-cell"></td>
                  </tr>
                ) : null}
              </React.Fragment>
              )
            })}
          </tbody>
          <tfoot>
            <tr style={{ background: '#f1f5f9', fontWeight: 700 }}>
              <td><strong>Total du mois</strong></td>
              {allAgentNames.map((agentName) => (
                <td key={`footer_agent_${agentName}`}></td>
              ))}
              <td className="planning-summary-cell planning-blue-cell">
                <strong>{planningRows.reduce((acc, r) => acc + (typeof r.etp === 'number' ? r.etp : 0), 0)}</strong>
              </td>
              <td className="planning-summary-cell planning-blue-cell">
                <strong>{planningRows.reduce((acc, r) => acc + Number(r.objective || 0), 0)}h</strong>
              </td>
              <td className="planning-summary-cell planning-blue-cell">
                <strong>{planningRows.reduce((acc, r) => acc + Number(r.requiredHours || 0), 0)}h</strong>
              </td>
              <td className="planning-summary-cell planning-blue-cell">
                <strong>{Math.round(planningRows.length * Number(chatLineCot || 0) * 100) / 100}</strong>
              </td>
              <td className="planning-summary-cell planning-blue-cell">
                <strong>{planningRows.reduce((acc, r) => acc + Number(r.generatedTotal || 0), 0)}h</strong>
              </td>
              <td className="planning-summary-cell planning-blue-cell"></td>
            </tr>
          </tfoot>
        </table>
      </div>
      {renderPlanningTableContextMenu()}
    </div>
  );
}
