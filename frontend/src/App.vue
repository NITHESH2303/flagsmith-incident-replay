<script setup>
import { computed, onMounted, ref } from 'vue'
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Database,
  ExternalLink,
  FileWarning,
  FlaskConical,
  GitBranch,
  Layers,
  Play,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Split,
  Terminal,
  XCircle,
  Zap,
} from 'lucide-vue-next'

const UNSEEN_ORDER_CSV = `invoice_id,amount,description
N7,42.50,"First line
with quoted break"
Q9,88.00,Normal row
`

const FLAG_META = {
  fast_parser: {
    label: 'fast_parser',
    role: 'One-pass streaming CSV row iterator (UTF-8 strict)',
  },
  dedupe_checker: {
    label: 'dedupe_checker',
    role: 'First-row ID pre-check & duplicate invoice filter',
  },
  innocent_banner: {
    label: 'innocent_banner',
    role: 'Non-importer UI control flag (unchanged baseline)',
  },
}

const SCENARIOS = [
  {
    id: 'interaction',
    title: 'Two-Flag Interaction',
    tag: 'Silent Loss',
    badgeClass: 'bg-rose-500/15 text-rose-300 border-rose-500/30',
    desc: 'HTTP 200 succeeds while INV-1 vanishes when fast_parser + dedupe_checker both turn ON.',
  },
  {
    id: 'bom_single_parser',
    title: 'UTF-8 BOM Fault',
    tag: 'Single Culprit',
    badgeClass: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
    desc: 'Byte-order mark breaks fast_parser alone; dedupe_checker is verified innocent.',
  },
  {
    id: 'unseen_order',
    title: 'Judge Sandbox',
    tag: 'No Manifest',
    badgeClass: 'bg-indigo-500/15 text-indigo-300 border-indigo-500/30',
    desc: 'Metamorphic --order-check moves the last row first to catch silent loss on unseen IDs (N7, Q9).',
  },
  {
    id: 'malformed',
    title: 'Bad CSV Control',
    tag: 'Safe Refusal',
    badgeClass: 'bg-slate-500/15 text-slate-300 border-slate-500/30',
    desc: 'Fails across all 4 Flagsmith settings—agent proves input is corrupt and refuses rollback.',
  },
]

const overview = ref({
  flagsmith_connected: false,
  flagsmith_error: null,
  flagsmith_url: 'http://127.0.0.1:18720',
  flags: {},
  baseline_exists: false,
  baseline_flags: null,
  gemini_configured: false,
  incidents: [],
  batches: {},
})

const fixtures = ref([])
const activePreset = ref('interaction')
const showCustomEditor = ref(false)
const batchIdInput = ref('batch-101')
const incidentIdInput = ref('inc-live-101')
const csvText = ref('')
const includeBom = ref(false)
const useManifest = ref(true)
const manifestText = ref('')
const forceCapture = ref(false)

const selectedIncidentId = ref(null)
const incidentDetail = ref(null)
const lastImportResult = ref(null)
const replayReport = ref(null)
const replayModeChoice = ref('auto')

const preferAdk = ref(true)
const agentSession = ref(null)
const selectedProposalIdx = ref(0)

const busy = ref({
  overview: false,
  demoSetup: false,
  importing: false,
  replay: false,
  agentStart: false,
  agentDecide: false,
  togglingFlag: null,
  scenarioRunning: null,
})
const toastError = ref(null)

const showFlagsmithUiLink = computed(() => {
  const url = overview.value.flagsmith_url
  if (!url) return false
  if (typeof window === 'undefined') return true
  const isRemoteHost = !['127.0.0.1', 'localhost'].includes(window.location.hostname)
  const isLocalFlagsmith = url.includes('127.0.0.1') || url.includes('localhost')
  return !(isRemoteHost && isLocalFlagsmith)
})

const flagNames = computed(() => {
  const keys = Object.keys(overview.value.flags || {})
  return keys.length ? keys : ['fast_parser', 'dedupe_checker', 'innocent_banner']
})

const activeBatchId = computed(() => {
  if (!selectedIncidentId.value) return lastImportResult.value?.batch_id || batchIdInput.value
  const incident = incidentDetail.value?.incident ||
    overview.value.incidents.find((item) => item.incident_id === selectedIncidentId.value)
  return incident?.batch_id || null
})
const activeBatchView = computed(() => overview.value.batches?.[activeBatchId.value] || null)

const activeReplay = computed(() => agentSession.value?.diagnosis || replayReport.value)

const activeEffects = computed(() => {
  const diag = activeReplay.value
  if (!diag) return []
  const items = []
  for (const [k, v] of Object.entries(diag.main_effects || {})) {
    items.push({ label: k, kind: 'Main Effect', value: Number(v) })
  }
  for (const [k, v] of Object.entries(diag.interaction_effects || {})) {
    items.push({ label: k, kind: 'Interaction', value: Number(v) })
  }
  return items
})

const selectedProposal = computed(() => {
  const list = agentSession.value?.proposals || []
  return list[selectedProposalIdx.value] || null
})

const importVisualRecords = computed(() => {
  const res = lastImportResult.value
  if (!res) return null
  const saved = (res.records || []).map((r) => ({
    id: r.invoice_id,
    amount: r.amount,
    status: 'saved',
  }))
  const missing = (res.reconcile?.missing_ids || []).map((id) => ({
    id,
    amount: null,
    status: 'dropped',
  }))
  return [...missing, ...saved]
})

const pipelineStep = computed(() => {
  if (!selectedIncidentId.value) return 1
  if (!agentSession.value && !activeReplay.value) return 1
  if (agentSession.value?.status === 'awaiting_approval') return 3
  if (agentSession.value?.status === 'recovered' || agentSession.value?.status === 'declined') return 4
  if (activeReplay.value) return 2
  return 1
})

async function apiJson(url, options = {}) {
  const resp = await fetch(url, options)
  const data = await resp.json().catch(() => ({}))
  if (!resp.ok) {
    throw new Error(data.detail || data.error || `HTTP ${resp.status}`)
  }
  return data
}

async function refreshOverview() {
  busy.value.overview = true
  toastError.value = null
  try {
    overview.value = await apiJson('/api/overview')
    if (!selectedIncidentId.value && !lastImportResult.value && overview.value.incidents?.length) {
      await selectIncident(overview.value.incidents[0].incident_id)
    }
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.overview = false
  }
}

async function loadFixtures() {
  try {
    const data = await apiJson('/api/fixtures')
    fixtures.value = data.fixtures || []
    applyPreset('interaction')
  } catch (err) {
    toastError.value = err.message
  }
}

function applyPreset(name) {
  activePreset.value = name
  if (name === 'unseen_order') {
    csvText.value = UNSEEN_ORDER_CSV
    includeBom.value = false
    useManifest.value = false
    manifestText.value = ''
    forceCapture.value = true
    batchIdInput.value = 'batch-unseen'
    incidentIdInput.value = 'inc-unseen-demo'
    replayModeChoice.value = 'order_check'
    return
  }
  const match = fixtures.value.find((f) => f.name === name)
  if (!match) return
  csvText.value = match.csv_text
  includeBom.value = Boolean(match.has_bom)
  useManifest.value = Boolean(match.manifest)
  manifestText.value = match.manifest ? JSON.stringify(match.manifest, null, 2) : ''
  forceCapture.value = name === 'malformed'
  if (name === 'interaction') {
    batchIdInput.value = 'batch-101'
    incidentIdInput.value = 'inc-live-101'
    replayModeChoice.value = 'standard'
  } else if (name === 'bom_single_parser') {
    batchIdInput.value = 'batch-bom'
    incidentIdInput.value = 'inc-live-bom'
    replayModeChoice.value = 'standard'
  } else if (name === 'malformed') {
    batchIdInput.value = 'batch-mal'
    incidentIdInput.value = 'inc-live-mal'
    replayModeChoice.value = 'standard'
  }
}

async function runScenario(name) {
  busy.value.scenarioRunning = name
  toastError.value = null
  try {
    applyPreset(name)
    await apiJson('/api/demo/setup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ fast_parser: true, dedupe_checker: true, innocent_banner: true }),
    })
    await submitImport()
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.scenarioRunning = null
  }
}

async function toggleFlag(flagName) {
  busy.value.togglingFlag = flagName
  toastError.value = null
  try {
    const next = !overview.value.flags[flagName]
    await apiJson('/api/flags/set', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ flag_name: flagName, enabled: next }),
    })
    await refreshOverview()
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.togglingFlag = null
  }
}

async function armDemoScenario() {
  busy.value.demoSetup = true
  toastError.value = null
  try {
    await apiJson('/api/demo/setup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ fast_parser: true, dedupe_checker: true, innocent_banner: true }),
    })
    await refreshOverview()
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.demoSetup = false
  }
}

async function saveBaselineNow() {
  busy.value.demoSetup = true
  toastError.value = null
  try {
    await apiJson('/snapshot-baseline', { method: 'POST' })
    await refreshOverview()
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.demoSetup = false
  }
}

async function submitImport() {
  busy.value.importing = true
  toastError.value = null
  agentSession.value = null
  replayReport.value = null
  try {
    const payload = includeBom.value ? `\uFEFF${csvText.value}` : csvText.value
    const fd = new FormData()
    fd.append('file', new Blob([payload], { type: 'text/csv' }), `${activePreset.value}.csv`)
    fd.append('batch_id', batchIdInput.value.trim() || 'default')
    if (incidentIdInput.value.trim()) {
      fd.append('incident_id', incidentIdInput.value.trim())
    }
    if (useManifest.value && manifestText.value.trim()) {
      fd.append('manifest_json', manifestText.value.trim())
    }
    fd.append('capture', forceCapture.value ? 'true' : 'auto')

    const res = await apiJson('/import', { method: 'POST', body: fd })
    lastImportResult.value = res
    selectedIncidentId.value = res.incident_id || null
    incidentDetail.value = null
    await refreshOverview()
    if (res.incident_id) {
      await selectIncident(res.incident_id)
    }
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.importing = false
  }
}

async function selectIncident(id) {
  selectedIncidentId.value = id
  incidentDetail.value = null
  replayReport.value = null
  agentSession.value = null
  selectedProposalIdx.value = 0
  try {
    const detail = await apiJson(`/api/incidents/${encodeURIComponent(id)}`)
    if (id === selectedIncidentId.value) incidentDetail.value = detail
  } catch (err) {
    toastError.value = err.message
  }
}

function resolvedOrderCheckParam() {
  if (replayModeChoice.value === 'order_check') return true
  if (replayModeChoice.value === 'standard') return false
  return null
}

async function runReplay() {
  const id = selectedIncidentId.value
  if (!id) return
  busy.value.replay = true
  toastError.value = null
  try {
    const report = await apiJson(
      `/api/incidents/${encodeURIComponent(id)}/replay`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ order_check: resolvedOrderCheckParam() }),
      },
    )
    if (id === selectedIncidentId.value) replayReport.value = report
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.replay = false
  }
}

async function startAgent() {
  const id = selectedIncidentId.value
  if (!id) return
  busy.value.agentStart = true
  toastError.value = null
  selectedProposalIdx.value = 0
  try {
    const res = await apiJson(
      `/api/incidents/${encodeURIComponent(id)}/agent/start`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          order_check: resolvedOrderCheckParam(),
          prefer_adk: preferAdk.value,
        }),
      },
    )
    if (id !== selectedIncidentId.value) return
    agentSession.value = res
    if (res.diagnosis) {
      replayReport.value = res.diagnosis
    }
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.agentStart = false
  }
}

async function decideAgent(approved) {
  const sessionId = agentSession.value?.session_id
  if (!sessionId) return
  busy.value.agentDecide = true
  toastError.value = null
  try {
    const picked = selectedProposal.value?.changes || {}
    const [flagName, newValue] = Object.entries(picked)[0] || [null, null]
    const res = await apiJson(`/api/agent/${encodeURIComponent(sessionId)}/decide`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        approved,
        flag_name: approved ? flagName : null,
        new_value: approved ? newValue : null,
      }),
    })
    if (agentSession.value?.session_id === sessionId) agentSession.value = res
    await refreshOverview()
  } catch (err) {
    toastError.value = err.message
  } finally {
    busy.value.agentDecide = false
  }
}

function trialFlags(trial) {
  return trial.flags || trial.consumed_flags || {}
}

function formatIds(ids) {
  if (!ids || !ids.length) return 'none'
  if (ids.length <= 5) return ids.join(', ')
  return `${ids.slice(0, 5).join(', ')} (+${ids.length - 5} more)`
}

function humanDiagnosis(code) {
  const labels = {
    flag_interaction: 'Two-Flag Interaction Isolated',
    single_culprit: 'Single Culprit Flag Isolated',
    already_passing: 'Environment Already Healthy',
    no_rollback_supported: 'Safe Refusal — No Flag Fix Exists',
    inconclusive: 'Inconclusive — Environment Drifted',
    ineligible_for_order_check: 'Ineligible for Order-Check',
    no_order_violation_detected: 'Order Independent at Captured Flags',
  }
  return labels[code] || code || 'Pending'
}

function humanReason(code) {
  const labels = {
    environment_changed_since_capture:
      'Live Flagsmith environment has changed since this incident was captured. Recapture or reset flags before running a remediation.',
    missing_capture_or_snapshot: 'Required capture snapshot files are missing.',
    symptom_not_reproducible: 'Isolated replay could not deterministically reproduce the captured failure.',
    no_flag_changes_detected: 'No flags differed between baseline and current Flagsmith snapshots.',
    attribution_limit_exceeded: 'More than 2 flags changed since baseline (exceeds 2×2 factorial scope).',
    missing_baseline_for_attribution: 'No baseline snapshot found to attribute changed flags.',
    malformed_csv: 'Input CSV failed structural validation.',
    duplicate_ids: 'Input contains repeated invoice IDs (excluded from distinct-ID order check).',
    single_row: 'At least two rows are required for order-permutation testing.',
    empty_csv: 'CSV has no data rows.',
  }
  return labels[code] || code
}

function humanSource(code) {
  const labels = {
    caller_manifest: 'Manifest Check',
    baseline_env: 'Baseline Snapshot Diff',
    independent_csv_reader: 'Independent CSV Reader',
    none: 'No Manifest (Capture Only)',
    unknown: 'Historical Bundle',
  }
  return labels[code] || code
}

function diagnosisBadgeClass(code) {
  if (code === 'already_passing') return 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
  if (code === 'single_culprit' || code === 'flag_interaction')
    return 'bg-amber-500/15 text-amber-300 border-amber-500/30'
  return 'bg-rose-500/15 text-rose-300 border-rose-500/30'
}

function isMinimalRepair(trial) {
  const proposals = activeReplay.value?.proposals || []
  const tFlags = trialFlags(trial)
  return proposals.some((p) => {
    const [k, v] = Object.entries(p.changes)[0] || []
    return k && tFlags[k] === v && trial.passed
  })
}

function formatSummaryHtml(text) {
  const escaped = String(text || '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
  return escaped
    .replace(
      /`([^`]+)`/g,
      '<code class="font-mono text-xs bg-white/10 text-indigo-200 px-1.5 py-0.5 rounded">$1</code>',
    )
    .replace(/\*\*([^*]+)\*\*/g, '<strong class="font-semibold text-white">$1</strong>')
}

onMounted(async () => {
  await loadFixtures()
  await refreshOverview()
})
</script>

<template>
  <div class="min-h-screen text-slate-100">
    <!-- Sticky Top Header -->
    <header class="sticky top-0 z-30 border-b border-white/10 bg-[#07090f]/85 backdrop-blur-xl">
      <div class="mx-auto flex max-w-[1440px] flex-wrap items-center justify-between gap-4 px-5 py-3.5">
        <div class="flex items-center gap-3.5">
          <div
            class="flex h-10 w-10 items-center justify-center rounded-xl bg-gradient-to-br from-indigo-500 to-violet-600 shadow-lg shadow-indigo-500/25 ring-1 ring-white/20"
          >
            <GitBranch class="h-5 w-5 text-white" />
          </div>
          <div>
            <div class="flex flex-wrap items-center gap-2.5">
              <h1 class="text-lg font-bold tracking-tight text-white">Incident Replay</h1>
              <span
                class="inline-flex items-center gap-1.5 rounded-full border border-indigo-400/30 bg-indigo-500/15 px-2.5 py-0.5 text-[11px] font-semibold text-indigo-200"
              >
                <Layers class="h-3 w-3" />
                Self-Hosted Flagsmith 2.295.2
              </span>
              <span
                class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-semibold"
                :class="
                  overview.flagsmith_connected
                    ? 'border-emerald-400/30 bg-emerald-500/15 text-emerald-300'
                    : 'border-rose-400/30 bg-rose-500/15 text-rose-300'
                "
              >
                <span
                  class="h-1.5 w-1.5 rounded-full"
                  :class="overview.flagsmith_connected ? 'animate-pulse bg-emerald-400' : 'bg-rose-400'"
                ></span>
                {{ overview.flagsmith_connected ? 'Environment Live' : 'Offline' }}
              </span>
            </div>
            <p class="mt-0.5 text-xs text-slate-400">
              Causal Feature-Flag Attribution &amp; Human-Gated Remediation Studio
            </p>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2.5">
          <span
            class="inline-flex items-center gap-1.5 rounded-full border border-white/10 bg-white/5 px-3 py-1 text-xs font-medium text-slate-200"
          >
            <Sparkles class="h-3.5 w-3.5 text-indigo-400" />
            {{ overview.gemini_configured ? 'Google ADK · Gemini 3 Flash' : 'Deterministic Engine' }}
          </span>

          <button
            class="inline-flex items-center gap-1.5 rounded-lg border border-white/15 bg-white/5 px-3 py-1.5 text-xs font-semibold text-slate-200 transition hover:bg-white/10 disabled:opacity-50"
            :disabled="busy.demoSetup"
            @click="saveBaselineNow"
          >
            <Database class="h-3.5 w-3.5 text-slate-400" />
            Save Baseline
          </button>

          <button
            class="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-md shadow-indigo-600/25 transition hover:bg-indigo-500 disabled:opacity-50"
            :disabled="busy.demoSetup"
            @click="armDemoScenario"
          >
            <RotateCcw class="h-3.5 w-3.5" />
            {{ busy.demoSetup ? 'Resetting...' : 'Reset Demo Flags' }}
          </button>

          <a
            v-if="showFlagsmithUiLink"
            :href="overview.flagsmith_url"
            target="_blank"
            rel="noopener"
            class="inline-flex items-center gap-1.5 rounded-lg border border-white/15 bg-white/5 px-3 py-1.5 text-xs font-semibold text-slate-200 transition hover:bg-white/10"
          >
            Flagsmith UI
            <ExternalLink class="h-3.5 w-3.5 text-slate-400" />
          </a>

          <button
            class="inline-flex items-center justify-center rounded-lg border border-white/15 bg-white/5 p-1.5 text-slate-300 transition hover:bg-white/10 disabled:opacity-50"
            :disabled="busy.overview"
            title="Refresh state"
            @click="refreshOverview"
          >
            <RefreshCw class="h-4 w-4" :class="{ 'animate-spin': busy.overview }" />
          </button>
        </div>
      </div>
    </header>

    <div class="mx-auto max-w-[1440px] space-y-5 px-5 py-6">
      <!-- Global Banners -->
      <div
        v-if="toastError"
        class="flex items-center gap-2.5 rounded-xl border border-rose-500/35 bg-rose-500/10 px-4 py-3 text-sm text-rose-200"
      >
        <AlertTriangle class="h-4 w-4 shrink-0 text-rose-400" />
        <span><strong>Error:</strong> {{ toastError }}</span>
      </div>

      <div
        v-if="!overview.flagsmith_connected && overview.flagsmith_error"
        class="flex items-center gap-2.5 rounded-xl border border-amber-500/35 bg-amber-500/10 px-4 py-3 text-sm text-amber-200"
      >
        <AlertTriangle class="h-4 w-4 shrink-0 text-amber-400" />
        <span><strong>Flagsmith Connection:</strong> {{ overview.flagsmith_error }}</span>
      </div>

      <!-- 1. Interactive Scenarios Launchpad -->
      <section>
        <div class="mb-2.5 flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <Zap class="h-4 w-4 text-indigo-400" />
            <h2 class="text-sm font-bold tracking-tight text-white">
              One-Click Incident Scenarios
            </h2>
            <span class="text-xs text-slate-400">
              Arms self-hosted Flagsmith, triggers <span class="font-mono text-slate-300">POST /import</span>, and captures the live state
            </span>
          </div>
          <button
            class="inline-flex items-center gap-1.5 rounded-lg border border-white/10 bg-white/5 px-3 py-1 text-xs font-medium text-slate-300 transition hover:bg-white/10"
            @click="showCustomEditor = !showCustomEditor"
          >
            <SlidersHorizontal class="h-3.5 w-3.5 text-indigo-400" />
            {{ showCustomEditor ? 'Hide Custom CSV Editor' : 'Customize CSV / Upload' }}
            <ChevronUp v-if="showCustomEditor" class="h-3.5 w-3.5" />
            <ChevronDown v-else class="h-3.5 w-3.5" />
          </button>
        </div>

        <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <div
            v-for="sc in SCENARIOS"
            :key="sc.id"
            class="group relative flex flex-col justify-between rounded-xl border p-4 transition-all"
            :class="
              activePreset === sc.id
                ? 'border-indigo-500/50 bg-indigo-500/[0.08] shadow-lg shadow-indigo-500/10'
                : 'border-white/10 bg-slate-900/60 hover:border-white/20 hover:bg-slate-900/90'
            "
          >
            <div>
              <div class="mb-2 flex items-center justify-between gap-2">
                <span class="text-sm font-bold text-white">{{ sc.title }}</span>
                <span class="rounded-full border px-2 py-0.5 text-[10.5px] font-semibold" :class="sc.badgeClass">
                  {{ sc.tag }}
                </span>
              </div>
              <p class="text-xs leading-relaxed text-slate-400">{{ sc.desc }}</p>
            </div>
            <div class="mt-3.5 flex items-center gap-2">
              <button
                class="inline-flex flex-1 items-center justify-center gap-1.5 rounded-lg bg-white/10 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-indigo-600 disabled:opacity-50"
                :disabled="!overview.flagsmith_connected || busy.scenarioRunning === sc.id"
                @click="runScenario(sc.id)"
              >
                <Play class="h-3 w-3 fill-current" />
                {{ busy.scenarioRunning === sc.id ? 'Running...' : 'Simulate Incident' }}
              </button>
              <button
                class="rounded-lg border border-white/10 px-2.5 py-1.5 text-xs font-medium text-slate-300 transition hover:bg-white/10"
                title="Load into custom CSV editor"
                @click="applyPreset(sc.id); showCustomEditor = true"
              >
                Edit
              </button>
            </div>
          </div>
        </div>

        <!-- Collapsible Custom CSV Editor -->
        <div
          v-if="showCustomEditor"
          class="mt-3 rounded-xl border border-white/10 bg-slate-900/80 p-4 shadow-xl"
        >
          <div class="grid gap-4 lg:grid-cols-12">
            <div class="space-y-3 lg:col-span-7">
              <div class="grid grid-cols-2 gap-3">
                <div>
                  <label class="mb-1 block text-xs font-semibold text-slate-300">Batch ID</label>
                  <input
                    v-model="batchIdInput"
                    class="w-full rounded-lg border border-white/15 bg-slate-950 px-3 py-1.5 font-mono text-xs text-white focus:border-indigo-500 focus:outline-none"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-xs font-semibold text-slate-300">Incident ID</label>
                  <input
                    v-model="incidentIdInput"
                    class="w-full rounded-lg border border-white/15 bg-slate-950 px-3 py-1.5 font-mono text-xs text-white focus:border-indigo-500 focus:outline-none"
                  />
                </div>
              </div>
              <div>
                <label class="mb-1 block text-xs font-semibold text-slate-300">
                  CSV Payload (try your own distinct invoice IDs)
                </label>
                <textarea
                  v-model="csvText"
                  rows="5"
                  class="w-full rounded-lg border border-white/15 bg-slate-950 p-2.5 font-mono text-xs leading-relaxed text-slate-200 focus:border-indigo-500 focus:outline-none"
                ></textarea>
              </div>
            </div>

            <div class="flex flex-col justify-between space-y-3 lg:col-span-5">
              <div class="space-y-2.5">
                <div class="flex flex-wrap gap-4 text-xs text-slate-300">
                  <label class="inline-flex cursor-pointer items-center gap-2">
                    <input v-model="includeBom" type="checkbox" class="accent-indigo-500" />
                    Prepend UTF-8 BOM
                  </label>
                  <label class="inline-flex cursor-pointer items-center gap-2">
                    <input v-model="useManifest" type="checkbox" class="accent-indigo-500" />
                    Attach Manifest JSON
                  </label>
                  <label class="inline-flex cursor-pointer items-center gap-2">
                    <input v-model="forceCapture" type="checkbox" class="accent-indigo-500" />
                    Force Capture on 200 OK
                  </label>
                </div>

                <div v-if="useManifest">
                  <label class="mb-1 block text-xs font-semibold text-slate-300">Expected Manifest JSON</label>
                  <textarea
                    v-model="manifestText"
                    rows="4"
                    class="w-full rounded-lg border border-white/15 bg-slate-950 p-2.5 font-mono text-xs text-slate-200 focus:border-indigo-500 focus:outline-none"
                  ></textarea>
                </div>
                <div
                  v-else
                  class="rounded-lg border border-indigo-500/25 bg-indigo-500/10 p-3 text-xs text-indigo-200"
                >
                  Running without a manifest: use <strong>Metamorphic --order-check</strong> on the right to discover silent row loss automatically.
                </div>
              </div>

              <button
                class="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-md shadow-indigo-600/25 transition hover:bg-indigo-500 disabled:opacity-50"
                :disabled="busy.importing || !overview.flagsmith_connected"
                @click="submitImport"
              >
                <Play class="h-3.5 w-3.5 fill-current" />
                {{ busy.importing ? 'Importing...' : 'Send Custom POST /import' }}
              </button>
            </div>
          </div>
        </div>
      </section>

      <!-- 2. Live Self-Hosted Flagsmith Strip -->
      <section class="grid gap-3 md:grid-cols-3">
        <div
          v-for="fname in flagNames"
          :key="fname"
          class="flex items-center justify-between gap-4 rounded-xl border p-3.5 transition-all"
          :class="
            overview.baseline_flags &&
            overview.baseline_flags[fname] !== undefined &&
            overview.baseline_flags[fname] !== overview.flags[fname]
              ? 'border-amber-500/40 bg-amber-500/[0.06]'
              : 'border-white/10 bg-slate-900/60'
          "
        >
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <span class="font-mono text-sm font-semibold text-white">{{ fname }}</span>
              <span
                v-if="
                  overview.baseline_flags &&
                  overview.baseline_flags[fname] !== undefined &&
                  overview.baseline_flags[fname] !== overview.flags[fname]
                "
                class="rounded-md bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300"
              >
                Drifted
              </span>
            </div>
            <p class="mt-0.5 truncate text-xs text-slate-400">
              {{ FLAG_META[fname]?.role || 'Flagsmith boolean release flag' }}
            </p>
            <div class="mt-1.5 flex items-center gap-3 text-[11px]">
              <span class="text-slate-400">
                Live:
                <strong
                  class="font-mono"
                  :class="overview.flags[fname] ? 'text-indigo-300' : 'text-slate-300'"
                >
                  {{ overview.flags[fname] ? 'ON' : 'OFF' }}
                </strong>
              </span>
              <span
                v-if="overview.baseline_flags && overview.baseline_flags[fname] !== undefined"
                class="text-slate-500"
              >
                Baseline:
                <span class="font-mono text-slate-400">
                  {{ overview.baseline_flags[fname] ? 'ON' : 'OFF' }}
                </span>
              </span>
            </div>
          </div>

          <button
            type="button"
            class="relative inline-flex h-6 w-11 shrink-0 cursor-pointer items-center rounded-full border transition-colors duration-200 disabled:opacity-40"
            :class="
              overview.flags[fname]
                ? 'border-indigo-400/50 bg-indigo-600'
                : 'border-white/15 bg-slate-800'
            "
            :disabled="!overview.flagsmith_connected || busy.togglingFlag === fname"
            :aria-label="`Toggle ${fname}`"
            @click="toggleFlag(fname)"
          >
            <span
              class="inline-block h-4 w-4 transform rounded-full bg-white shadow transition-transform duration-200"
              :class="overview.flags[fname] ? 'translate-x-6' : 'translate-x-1'"
            ></span>
          </button>
        </div>
      </section>

      <!-- 3. Main Investigation Workspace -->
      <main class="grid items-start gap-5 lg:grid-cols-12">
        <!-- Left Column (5 cols): False-Green Monitor + Stored Batch + Incident History -->
        <div class="space-y-5 lg:col-span-5">
          <!-- False Green vs Reality Card -->
          <section class="rounded-2xl border border-white/10 bg-slate-900/65 p-5 shadow-xl">
            <div class="mb-4 flex items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <Activity class="h-4 w-4 text-indigo-400" />
                <h2 class="text-sm font-bold text-white">Live Endpoint Telemetry</h2>
              </div>
              <span class="font-mono text-xs text-slate-400">POST /import</span>
            </div>

            <div
              v-if="!lastImportResult"
              class="rounded-xl border border-dashed border-white/10 bg-slate-950/50 p-6 text-center text-xs text-slate-400"
            >
              Select a scenario above and click <strong class="text-slate-200">Simulate Incident</strong> to observe how silent loss bypasses HTTP 200 checks.
            </div>

            <div v-else class="space-y-3.5">
              <!-- Split Comparison -->
              <div class="grid grid-cols-2 gap-3">
                <div class="rounded-xl border border-emerald-500/25 bg-emerald-500/[0.07] p-3">
                  <div class="text-[11px] font-medium text-emerald-300/80">What HTTP Monitoring Sees</div>
                  <div class="mt-1 flex items-center gap-1.5 text-sm font-bold text-emerald-300">
                    <CheckCircle2 class="h-4 w-4" />
                    HTTP 200 OK
                  </div>
                  <div class="mt-0.5 text-[11px] text-slate-400">
                    {{ lastImportResult.status === 'ok' ? 'No exception thrown' : 'Parser rejected payload' }}
                  </div>
                </div>

                <div
                  class="rounded-xl border p-3"
                  :class="
                    lastImportResult.status !== 'ok' ||
                    (lastImportResult.reconcile && !lastImportResult.reconcile.matched)
                      ? 'border-rose-500/35 bg-rose-500/10'
                      : 'border-emerald-500/25 bg-emerald-500/[0.07]'
                  "
                >
                  <div class="text-[11px] font-medium text-slate-300">Data Reality</div>
                  <div
                    class="mt-1 flex items-center gap-1.5 text-sm font-bold"
                    :class="
                      lastImportResult.status !== 'ok' ||
                      (lastImportResult.reconcile && !lastImportResult.reconcile.matched)
                        ? 'text-rose-300'
                        : 'text-emerald-300'
                    "
                  >
                    <ShieldAlert
                      v-if="
                        lastImportResult.status !== 'ok' ||
                        (lastImportResult.reconcile && !lastImportResult.reconcile.matched)
                      "
                      class="h-4 w-4"
                    />
                    <CheckCircle2 v-else class="h-4 w-4" />
                    {{
                      lastImportResult.status !== 'ok'
                        ? 'Import Error'
                        : lastImportResult.reconcile && !lastImportResult.reconcile.matched
                          ? `${lastImportResult.reconcile.missing_ids.length} Record Dropped`
                          : `${lastImportResult.records.length} Saved Intact`
                    }}
                  </div>
                  <div class="mt-0.5 text-[11px] text-slate-400">
                    {{ humanSource(lastImportResult.expected_source) }}
                  </div>
                </div>
              </div>

              <!-- Error or Visual Record Pills -->
              <div
                v-if="lastImportResult.error"
                class="rounded-xl border border-rose-500/30 bg-rose-950/40 p-3 font-mono text-xs text-rose-200"
              >
                {{ lastImportResult.error }}
              </div>

              <div v-else-if="importVisualRecords?.length" class="flex flex-wrap gap-2">
                <div
                  v-for="item in importVisualRecords"
                  :key="item.id"
                  class="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium"
                  :class="
                    item.status === 'dropped'
                      ? 'border-rose-500/40 bg-rose-500/15 text-rose-200'
                      : 'border-emerald-500/30 bg-emerald-500/10 text-emerald-200'
                  "
                >
                  <XCircle v-if="item.status === 'dropped'" class="h-3.5 w-3.5 text-rose-400" />
                  <CheckCircle2 v-else class="h-3.5 w-3.5 text-emerald-400" />
                  <span class="font-mono font-semibold">{{ item.id }}</span>
                  <span v-if="item.status === 'dropped'" class="text-[10.5px] font-semibold uppercase text-rose-300">
                    Dropped
                  </span>
                  <span v-else class="tabular text-[11px] text-emerald-300/80">
                    ${{ Number(item.amount).toFixed(2) }}
                  </span>
                </div>
              </div>

              <div
                v-if="lastImportResult.incident_id"
                class="flex items-center justify-between rounded-lg border border-indigo-400/25 bg-indigo-500/10 px-3 py-2 text-xs text-indigo-200"
              >
                <span>Captured incident bundle ready for replay</span>
                <span class="font-mono font-semibold">{{ lastImportResult.incident_id }}</span>
              </div>
            </div>
          </section>

          <!-- Batch Storage Readback -->
          <section class="rounded-2xl border border-white/10 bg-slate-900/65 p-5 shadow-xl">
            <div class="mb-3 flex items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <Database class="h-4 w-4 text-emerald-400" />
                <h2 class="text-sm font-bold text-white">Persisted Batch Store</h2>
              </div>
              <span class="rounded-full border border-white/10 bg-white/5 px-2.5 py-0.5 font-mono text-[11px] text-slate-300">
                {{ activeBatchId ? `${activeBatchId} · ${activeBatchView?.count || 0} rows` : 'Batch ID unavailable' }}
              </span>
            </div>

            <div
              v-if="activeBatchView?.records?.length"
              class="overflow-hidden rounded-xl border border-white/10 bg-slate-950/60"
            >
              <table class="w-full text-left text-xs">
                <thead class="border-b border-white/10 bg-white/[0.03] text-[11px] uppercase tracking-wider text-slate-400">
                  <tr>
                    <th class="px-3 py-2">Invoice</th>
                    <th class="px-3 py-2">Amount</th>
                    <th class="px-3 py-2">Description</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-white/5">
                  <tr v-for="rec in activeBatchView.records" :key="rec.invoice_id">
                    <td class="px-3 py-2 font-mono font-semibold text-white">{{ rec.invoice_id }}</td>
                    <td class="tabular px-3 py-2 font-mono text-emerald-300">
                      ${{ Number(rec.amount).toFixed(2) }}
                    </td>
                    <td class="whitespace-pre-line px-3 py-2 text-slate-400">{{ rec.description }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div
              v-else
              class="rounded-xl border border-dashed border-white/10 bg-slate-950/40 p-5 text-center text-xs text-slate-500"
            >
              No saved rows yet for this batch.
            </div>
          </section>

          <!-- Captured Incident Bundles -->
          <section class="rounded-2xl border border-white/10 bg-slate-900/65 p-5 shadow-xl">
            <div class="mb-3 flex items-center justify-between">
              <div class="flex items-center gap-2">
                <Terminal class="h-4 w-4 text-slate-400" />
                <h2 class="text-sm font-bold text-white">Captured Bundles</h2>
              </div>
              <span class="text-xs text-slate-400">{{ overview.incidents?.length || 0 }} recorded</span>
            </div>

            <div v-if="overview.incidents?.length" class="max-h-56 space-y-2 overflow-y-auto pr-1">
              <button
                v-for="inc in overview.incidents"
                :key="inc.incident_id"
                class="flex w-full items-center justify-between rounded-xl border px-3 py-2.5 text-left transition"
                :class="
                  selectedIncidentId === inc.incident_id
                    ? 'border-indigo-500/60 bg-indigo-500/15'
                    : 'border-white/10 bg-slate-950/50 hover:border-white/20'
                "
                @click="selectIncident(inc.incident_id)"
              >
                <div>
                  <div class="font-mono text-xs font-semibold text-white">{{ inc.incident_id }}</div>
                  <div class="mt-0.5 text-[11px] text-slate-400">
                    Batch <span class="font-mono">{{ inc.batch_id || 'none' }}</span> ·
                    {{ humanSource(inc.expected_source) }}
                  </div>
                </div>
                <span
                  class="rounded-full border px-2 py-0.5 text-[10.5px] font-semibold"
                  :class="
                    inc.status !== 'ok' || (inc.reconcile && !inc.reconcile.matched)
                      ? 'border-rose-500/35 bg-rose-500/15 text-rose-300'
                      : 'border-amber-500/35 bg-amber-500/15 text-amber-300'
                  "
                >
                  {{
                    inc.status !== 'ok'
                      ? 'Error'
                      : inc.reconcile?.missing_ids?.length
                        ? `Missing ${inc.reconcile.missing_ids.join(', ')}`
                        : `${inc.record_count} saved`
                  }}
                </span>
              </button>
            </div>
            <div
              v-else
              class="rounded-xl border border-dashed border-white/10 p-5 text-center text-xs text-slate-500"
            >
              No captured incidents yet.
            </div>
          </section>
        </div>

        <!-- Right Column (7 cols): Causal Replay Studio + ADK Human Approval Gate -->
        <div class="space-y-5 lg:col-span-7">
          <!-- Track 3: Causal Replay Matrix -->
          <section class="rounded-2xl border border-white/10 bg-slate-900/65 p-5 shadow-xl">
            <div class="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div>
                <div class="flex items-center gap-2">
                  <FlaskConical class="h-4 w-4 text-indigo-400" />
                  <h2 class="text-sm font-bold text-white">Causal Flagsmith SDK Replay</h2>
                  <span class="rounded-md border border-white/10 bg-white/5 px-2 py-0.5 text-[10.5px] font-semibold text-slate-300">
                    Track 3
                  </span>
                </div>
                <p class="mt-0.5 text-xs text-slate-400">
                  Evaluates changed OSS Flagsmith snapshots across isolated 2×2 combinations
                </p>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <select
                  v-model="replayModeChoice"
                  class="rounded-lg border border-white/15 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-200 focus:border-indigo-500 focus:outline-none"
                >
                  <option value="auto">Detection: Auto</option>
                  <option value="standard">Detection: Manifest / Baseline</option>
                  <option value="order_check">Detection: Metamorphic (--order-check)</option>
                </select>
                <button
                  class="inline-flex items-center gap-1.5 rounded-lg border border-white/15 bg-white/10 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-white/15 disabled:opacity-45"
                  :disabled="!selectedIncidentId || busy.replay"
                  @click="runReplay"
                >
                  <FlaskConical class="h-3.5 w-3.5 text-indigo-300" />
                  {{ busy.replay ? 'Replaying...' : 'Run 2×2 Replay' }}
                </button>
              </div>
            </div>

            <div
              v-if="!selectedIncidentId"
              class="rounded-xl border border-dashed border-white/10 bg-slate-950/40 p-8 text-center text-xs text-slate-400"
            >
              Simulate an incident on the left or pick a captured bundle to run isolated Flagsmith replay.
            </div>

            <div v-else class="space-y-4">
              <!-- Snapshot Diff Banner -->
              <div
                v-if="incidentDetail"
                class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-white/10 bg-slate-950/60 px-3.5 py-2.5 text-xs"
              >
                <div class="flex flex-wrap items-center gap-2">
                  <span class="text-slate-400">Changed in Flagsmith:</span>
                  <template v-if="incidentDetail.changed_flags?.length">
                    <span
                      v-for="cf in incidentDetail.changed_flags"
                      :key="cf"
                      class="rounded-md border border-amber-400/30 bg-amber-500/15 px-2 py-0.5 font-mono text-[11px] font-semibold text-amber-200"
                    >
                      {{ cf }}
                    </span>
                  </template>
                  <span v-else class="font-mono text-slate-400">none</span>
                </div>

                <span
                  v-if="activeReplay"
                  class="rounded-full border px-2.5 py-0.5 text-[11px] font-semibold"
                  :class="diagnosisBadgeClass(activeReplay.diagnosis)"
                >
                  {{ humanDiagnosis(activeReplay.diagnosis) }}
                </span>
              </div>

              <div
                v-if="!activeReplay"
                class="rounded-xl border border-dashed border-white/10 bg-slate-950/40 p-6 text-center text-xs text-slate-400"
              >
                Click <strong class="text-slate-200">Run 2×2 Replay</strong> or launch the <strong class="text-indigo-300">Google ADK Agent</strong> below to isolate the root cause.
              </div>

              <template v-else>
                <div
                  v-if="activeReplay.reason"
                  class="flex items-start gap-2.5 rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 text-xs text-amber-200"
                >
                  <FileWarning class="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
                  <span>{{ humanReason(activeReplay.reason) }}</span>
                </div>

                <!-- Metamorphic Row-Order Visualizer -->
                <div
                  v-if="activeReplay.order_check && activeReplay.captured_pair"
                  class="rounded-xl border border-indigo-500/30 bg-indigo-500/[0.08] p-3.5"
                >
                  <div class="mb-2 flex items-center gap-2 text-xs font-bold text-indigo-200">
                    <Split class="h-4 w-4 text-indigo-400" />
                    Metamorphic Check — Moving Last CSV Row to Front Exposed Silent Loss
                  </div>
                  <div class="grid gap-3 sm:grid-cols-2">
                    <div class="rounded-lg border border-white/10 bg-slate-950/60 p-2.5">
                      <div class="text-[11px] text-slate-400">Original Order Retained</div>
                      <div class="mt-1 font-mono text-xs font-semibold text-white">
                        {{ formatIds(activeReplay.captured_pair.original_ids) }}
                      </div>
                      <div class="mt-1 text-[11px] text-rose-300">
                        Only in original:
                        <strong class="font-mono">{{ formatIds(activeReplay.captured_pair.only_in_original) }}</strong>
                      </div>
                    </div>
                    <div class="rounded-lg border border-white/10 bg-slate-950/60 p-2.5">
                      <div class="text-[11px] text-slate-400">Reordered (Last → First) Retained</div>
                      <div class="mt-1 font-mono text-xs font-semibold text-white">
                        {{ formatIds(activeReplay.captured_pair.reordered_ids) }}
                      </div>
                      <div class="mt-1 text-[11px] text-rose-300">
                        Only in reordered:
                        <strong class="font-mono">{{ formatIds(activeReplay.captured_pair.only_in_reordered) }}</strong>
                      </div>
                    </div>
                  </div>
                </div>

                <!-- 2x2 Quadrant Grid -->
                <div v-if="activeReplay.trials?.length" class="grid gap-3 sm:grid-cols-2">
                  <div
                    v-for="(trial, idx) in activeReplay.trials"
                    :key="idx"
                    class="rounded-xl border p-3.5 transition"
                    :class="
                      trial.passed
                        ? 'border-emerald-500/30 bg-emerald-500/[0.06]'
                        : 'border-rose-500/35 bg-rose-500/[0.08]'
                    "
                  >
                    <div class="mb-2 flex items-center justify-between gap-2">
                      <div class="flex flex-wrap gap-1.5">
                        <span
                          v-for="f in activeReplay.changed_flags?.length ? activeReplay.changed_flags : Object.keys(trialFlags(trial))"
                          :key="f"
                          class="rounded-md border px-2 py-0.5 font-mono text-[11px] font-semibold"
                          :class="
                            trialFlags(trial)[f]
                              ? 'border-indigo-400/35 bg-indigo-500/20 text-indigo-200'
                              : 'border-white/10 bg-slate-950/70 text-slate-400'
                          "
                        >
                          {{ f }}: {{ trialFlags(trial)[f] ? 'ON' : 'OFF' }}
                        </span>
                      </div>
                      <span
                        class="rounded-full px-2 py-0.5 text-[10.5px] font-bold uppercase"
                        :class="
                          trial.passed
                            ? 'bg-emerald-500/20 text-emerald-300'
                            : 'bg-rose-500/20 text-rose-300'
                        "
                      >
                        {{ trial.passed ? 'Pass' : trial.status === 'error' ? 'Error' : 'Fail' }}
                      </span>
                    </div>

                    <div class="flex items-center justify-between gap-2 text-xs">
                      <span v-if="trial.status === 'error'" class="font-mono text-rose-200">
                        {{ trial.error }}
                      </span>
                      <span v-else-if="activeReplay.order_check" class="font-mono text-slate-300">
                        Orig: [{{ formatIds(trial.original_ids) }}] · Reord: [{{ formatIds(trial.reordered_ids) }}]
                      </span>
                      <span v-else-if="trial.passed" class="text-emerald-200">
                        All records reconciled intact
                      </span>
                      <span v-else class="font-mono text-rose-200">
                        Silently dropped: {{ formatIds(trial.missing_ids || trial.reconcile?.missing_ids) }}
                      </span>

                      <span
                        v-if="isMinimalRepair(trial)"
                        class="shrink-0 rounded border border-emerald-400/40 bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-bold text-emerald-200"
                      >
                        SAFE FIX
                      </span>
                    </div>
                  </div>
                </div>

                <!-- DoE Causal Impact Bars -->
                <div v-if="activeEffects.length" class="grid gap-3 sm:grid-cols-3">
                  <div
                    v-for="eff in activeEffects"
                    :key="eff.label"
                    class="flex flex-col justify-between rounded-xl border border-white/10 bg-slate-950/60 p-3"
                  >
                    <div class="flex items-start justify-between gap-2 text-xs">
                      <span class="font-mono font-semibold text-white">{{ eff.label }}</span>
                      <span class="tabular shrink-0 font-mono text-[11px] text-slate-300">
                        {{ eff.value >= 0 ? `+${(eff.value * 100).toFixed(0)}%` : `${(eff.value * 100).toFixed(0)}%` }}
                      </span>
                    </div>
                    <div class="mt-2">
                      <div class="mb-1 text-[10.5px] text-slate-500">{{ eff.kind }} on failure rate</div>
                      <div class="h-1.5 w-full overflow-hidden rounded-full bg-white/10">
                        <div
                          class="h-full rounded-full bg-gradient-to-r from-indigo-500 to-rose-500 transition-all duration-300"
                          :style="{ width: `${Math.min(100, Math.round(Math.abs(eff.value) * 100))}%` }"
                        ></div>
                      </div>
                    </div>
                  </div>
                </div>
              </template>
            </div>
          </section>

          <!-- Track 2: AI Agent & Human Approval Gate -->
          <section class="rounded-2xl border border-white/10 bg-slate-900/65 p-5 shadow-xl">
            <div class="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div>
                <div class="flex items-center gap-2">
                  <Bot class="h-4 w-4 text-emerald-400" />
                  <h2 class="text-sm font-bold text-white">AI Remediation Agent &amp; Human Gate</h2>
                  <span class="rounded-md border border-white/10 bg-white/5 px-2 py-0.5 text-[10.5px] font-semibold text-slate-300">
                    Track 2
                  </span>
                </div>
                <p class="mt-0.5 text-xs text-slate-400">
                  Google ADK pauses before any Flagsmith Management API write via <span class="font-mono text-slate-300">require_confirmation=True</span>
                </p>
              </div>

              <div class="flex flex-wrap items-center gap-3">
                <label class="inline-flex cursor-pointer items-center gap-1.5 text-xs text-slate-300">
                  <input v-model="preferAdk" type="checkbox" class="accent-indigo-500" />
                  Google ADK Reasoning
                </label>
                <button
                  class="inline-flex items-center gap-1.5 rounded-lg bg-gradient-to-r from-indigo-600 to-violet-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-md shadow-indigo-600/25 transition hover:brightness-110 disabled:opacity-45"
                  :disabled="!selectedIncidentId || busy.agentStart || !overview.flagsmith_connected"
                  @click="startAgent"
                >
                  <Sparkles class="h-3.5 w-3.5" />
                  {{ busy.agentStart ? 'Analyzing...' : 'Diagnose & Propose Fix' }}
                </button>
              </div>
            </div>

            <!-- 4-Step Execution Pipeline Bar -->
            <div class="mb-4 grid grid-cols-4 gap-2 text-[11px]">
              <div
                v-for="st in [
                  { n: 1, label: 'Capture Diff' },
                  { n: 2, label: '2×2 Replay' },
                  { n: 3, label: 'Human Gate' },
                  { n: 4, label: 'Patch & Verify' },
                ]"
                :key="st.n"
                class="flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                :class="
                  pipelineStep > st.n || (pipelineStep === 4 && st.n === 4)
                    ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-300'
                    : pipelineStep === st.n
                      ? 'border-indigo-500/45 bg-indigo-500/15 text-indigo-200'
                      : 'border-white/5 bg-slate-950/40 text-slate-500'
                "
              >
                <span
                  class="flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] font-bold"
                  :class="
                    pipelineStep >= st.n ? 'bg-white/15 text-white' : 'bg-white/5 text-slate-500'
                  "
                >
                  {{ st.n }}
                </span>
                <span class="truncate">{{ st.label }}</span>
              </div>
            </div>

            <div
              v-if="!agentSession"
              class="rounded-xl border border-dashed border-white/10 bg-slate-950/40 p-6 text-center text-xs text-slate-400"
            >
              Launch <strong class="text-white">Diagnose &amp; Propose Fix</strong> to inspect causal evidence and review the proposed Flagsmith change before it goes live.
            </div>

            <div v-else class="space-y-4">
              <!-- Telemetry Strip -->
              <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
                <div class="flex flex-wrap items-center gap-2">
                  <span
                    class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 font-semibold"
                    :class="
                      agentSession.mode === 'adk_live'
                        ? 'border-indigo-400/35 bg-indigo-500/15 text-indigo-200'
                        : 'border-slate-400/30 bg-slate-500/15 text-slate-200'
                    "
                  >
                    <Bot class="h-3.5 w-3.5" />
                    {{
                      agentSession.mode === 'adk_live'
                        ? 'Google ADK · Confirmation Gate Active'
                        : 'Deterministic Controller Boundary'
                    }}
                  </span>
                  <span
                    v-if="agentSession.diagnosis?.elapsed_seconds !== undefined"
                    class="inline-flex items-center gap-1 rounded-full border border-white/10 bg-white/5 px-2.5 py-0.5 font-mono text-[11px] text-slate-300"
                  >
                    <Clock class="h-3 w-3 text-emerald-400" />
                    {{ agentSession.diagnosis.elapsed_seconds }}s replay
                  </span>
                  <span
                    v-if="agentSession.diagnosis?.env_fingerprint"
                    class="rounded-full border border-white/10 bg-white/5 px-2.5 py-0.5 font-mono text-[11px] text-slate-400"
                  >
                    Lock {{ agentSession.diagnosis.env_fingerprint.slice(0, 10) }}
                  </span>
                </div>

                <span
                  class="rounded-full border px-2.5 py-0.5 text-[11px] font-semibold capitalize"
                  :class="
                    agentSession.status === 'recovered'
                      ? 'border-emerald-400/35 bg-emerald-500/15 text-emerald-300'
                      : agentSession.status === 'declined' || agentSession.status === 'blocked'
                        ? 'border-rose-400/35 bg-rose-500/15 text-rose-300'
                        : 'border-amber-400/35 bg-amber-500/15 text-amber-200'
                  "
                >
                  {{ agentSession.status.replaceAll('_', ' ') }}
                </span>
              </div>

              <!-- Agent Narrative -->
              <div
                class="rounded-xl border border-white/10 bg-slate-950/70 p-4 text-[13px] leading-relaxed text-slate-200"
                v-html="formatSummaryHtml(agentSession.agent_summary)"
              ></div>

              <!-- HUMAN APPROVAL GATE -->
              <div
                v-if="agentSession.status === 'awaiting_approval'"
                class="rounded-xl border border-indigo-500/40 bg-indigo-500/[0.08] p-4"
              >
                <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-2 text-sm font-bold text-white">
                    <ShieldAlert class="h-4 w-4 text-amber-400" />
                    Human Sign-Off Required Before Live Flagsmith Write
                  </div>
                  <span class="rounded border border-indigo-400/30 bg-indigo-500/15 px-2 py-0.5 font-mono text-[11px] text-indigo-200">
                    Management API PATCH
                  </span>
                </div>

                <p class="mb-3 text-xs text-slate-300">
                  Choose a verified rollback below. Nothing in Flagsmith changes until you approve; on approval the agent patches Flagsmith, retries <span class="font-mono text-white">POST /import</span>, and reconciles batch <span class="font-mono text-white">{{ agentSession.batch_id }}</span>.
                </p>

                <!-- Verified Options -->
                <div class="mb-3 grid gap-2.5 sm:grid-cols-2">
                  <button
                    v-for="(prop, idx) in agentSession.proposals"
                    :key="idx"
                    class="rounded-xl border p-3 text-left transition"
                    :class="
                      selectedProposalIdx === idx
                        ? 'border-emerald-400/60 bg-emerald-500/15 shadow-sm'
                        : 'border-white/10 bg-slate-950/60 hover:border-white/25'
                    "
                    @click="selectedProposalIdx = idx"
                  >
                    <div class="flex items-center justify-between gap-2">
                      <span class="font-mono text-xs font-bold text-white">
                        {{
                          Object.entries(prop.changes)
                            .map(([k, v]) => `${v ? 'Enable' : 'Disable'} ${k}`)
                            .join(', ')
                        }}
                      </span>
                      <span
                        v-if="selectedProposalIdx === idx"
                        class="rounded-full bg-emerald-500/25 px-2 py-0.5 text-[10px] font-bold text-emerald-200"
                      >
                        Selected
                      </span>
                    </div>
                    <div class="mt-1 text-[11.5px] text-slate-400">
                      Keeps enabled:
                      <span class="font-mono text-slate-200">
                        {{ prop.kept_enabled?.length ? prop.kept_enabled.join(', ') : 'none' }}
                      </span>
                    </div>
                  </button>
                </div>

                <!-- GitHub-PR Style Flag Diff Preview -->
                <div
                  v-if="selectedProposal"
                  class="mb-4 overflow-hidden rounded-lg border border-white/10 bg-slate-950 font-mono text-xs"
                >
                  <div class="border-b border-white/10 bg-white/[0.03] px-3 py-1.5 text-[11px] text-slate-400">
                    Flagsmith Environment Diff · Billing / Demo
                  </div>
                  <div class="space-y-1 p-3">
                    <div
                      v-for="(val, key) in selectedProposal.changes"
                      :key="key"
                      class="space-y-0.5"
                    >
                      <div class="rounded bg-rose-500/15 px-2 py-0.5 text-rose-300">
                        - {{ key }}: {{ !val }}
                      </div>
                      <div class="rounded bg-emerald-500/15 px-2 py-0.5 text-emerald-300">
                        + {{ key }}: {{ val }}
                      </div>
                    </div>
                  </div>
                </div>

                <div class="flex flex-wrap items-center gap-2.5">
                  <button
                    class="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-4 py-2 text-xs font-semibold text-white shadow-md shadow-emerald-600/25 transition hover:bg-emerald-500 disabled:opacity-50"
                    :disabled="busy.agentDecide"
                    @click="decideAgent(true)"
                  >
                    <ShieldCheck class="h-4 w-4" />
                    {{ busy.agentDecide ? 'Applying & Verifying...' : 'Approve & Patch Flagsmith' }}
                  </button>
                  <button
                    class="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/10 px-4 py-2 text-xs font-semibold text-rose-200 transition hover:bg-rose-500/20 disabled:opacity-50"
                    :disabled="busy.agentDecide"
                    @click="decideAgent(false)"
                  >
                    <XCircle class="h-4 w-4" />
                    Decline (Leave Flagsmith Untouched)
                  </button>
                </div>
              </div>

              <!-- Declined Banner -->
              <div
                v-else-if="agentSession.status === 'declined'"
                class="flex items-center gap-2.5 rounded-xl border border-rose-500/35 bg-rose-500/10 p-4 text-xs text-rose-200"
              >
                <XCircle class="h-4 w-4 shrink-0 text-rose-400" />
                <span>
                  <strong>Declined by Human Operator:</strong> Self-hosted Flagsmith remained completely untouched.
                </span>
              </div>

              <!-- Blocked Banner -->
              <div
                v-else-if="agentSession.status === 'blocked'"
                class="flex items-center gap-2.5 rounded-xl border border-rose-500/35 bg-rose-500/10 p-4 text-xs text-rose-200"
              >
                <ShieldAlert class="h-4 w-4 shrink-0 text-rose-400" />
                <span><strong>Safety Guard Blocked Write:</strong> {{ agentSession.applied?.error }}</span>
              </div>

              <!-- Recovery Verification Card -->
              <div
                v-else-if="agentSession.retry"
                class="rounded-xl border border-emerald-500/35 bg-emerald-500/10 p-4"
              >
                <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-2 text-sm font-bold text-emerald-200">
                    <ShieldCheck class="h-4 w-4 text-emerald-400" />
                    {{ agentSession.retry.recovered ? 'Verified Recovery Complete' : 'Retry Finished' }}
                  </div>
                  <span
                    class="rounded-full border border-emerald-400/30 bg-emerald-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-200"
                  >
                    SDK Served Flags Verified
                  </span>
                </div>

                <div class="grid gap-2 text-xs sm:grid-cols-3">
                  <div class="rounded-lg border border-white/10 bg-slate-950/60 p-2.5">
                    <div class="text-[11px] text-slate-400">Flagsmith Patch</div>
                    <div class="mt-0.5 font-mono font-semibold text-white">
                      {{
                        Object.entries(agentSession.applied?.changed || {})
                          .map(([k, v]) => `${k} → ${v ? 'ON' : 'OFF'}`)
                          .join(', ')
                      }}
                    </div>
                  </div>
                  <div class="rounded-lg border border-white/10 bg-slate-950/60 p-2.5">
                    <div class="text-[11px] text-slate-400">Restored Batch</div>
                    <div class="mt-0.5 font-mono font-semibold text-emerald-300">
                      {{ agentSession.retry.batch_id }} ({{ agentSession.retry.records?.length || 0 }} rows)
                    </div>
                  </div>
                  <div class="rounded-lg border border-white/10 bg-slate-950/60 p-2.5">
                    <div class="text-[11px] text-slate-400">Isolation Speed</div>
                    <div class="mt-0.5 flex items-center gap-1 font-mono font-semibold text-indigo-300">
                      {{ agentSession.diagnosis?.elapsed_seconds }}s
                      <ArrowRight class="h-3 w-3" />
                      1-click fix
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </section>
        </div>
      </main>
    </div>
  </div>
</template>
