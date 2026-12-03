/**
 * Pure view state for the runner display.
 *
 * The Python side owns the pipeline and streams RunEvents over a loopback
 * socket; everything here is a fold of those events plus the formatting the
 * panes render. No renderer, so it is testable on its own.
 */

export interface Ticket {
  id: number | string
  title: string
  status: string
  rounds?: number | null
  blocked_reason?: string | null
}

export interface RunEvent {
  kind: string
  payload: Record<string, any>
}

export interface Stats {
  calls: number
  inputTokens: number
  outputTokens: number
  nanoAiu: number | null
  unknownCostCalls: number
}

export interface Artefacts {
  files: string[]
  commits: { sha: string; ticketId: number | string; title: string; files: string[] }[]
  prUrl: string
}

export interface WorktreeState {
  path: string
  branch: string
  head: string
  dirty: boolean
  uncommitted: string[]
}

export interface BlockedTicket {
  id: number | string
  title: string
  stage: string
  reason: string
  causes: string[]
}

export interface Summary {
  done: number
  blocked: number
  branch: string
  worktree: string
  prUrl: string
  usage: string
  budget: string
  budgetExhausted: boolean
  planOnly: boolean
  stopped: boolean
  /** the ticket count of a plan over max_tickets, which was not built; 0 otherwise */
  planTooLarge?: number
  maxTickets?: number
  error: string
  artefacts: Artefacts
  worktreeState: WorktreeState
  stateDir: string
  blockedTickets: BlockedTicket[]
  notes: string[]
  /** --deploy runs only: the Definition of Done and each of its gates */
  deploy?: boolean
  dodMet?: boolean
  dodFailedGate?: string
  gates?: Record<string, string | null>
}

export interface ViewState {
  issue: string
  issueRef: string
  phase: string
  branch: string
  tickets: Ticket[]
  stopMessage: string
  finished: boolean
  summary: Summary | null
  stats: Stats
  currentRole: string | null
  /** epoch ms the current model call started, or null between calls */
  callStartedAt: number | null
  /** epoch ms the run started; shifted by a replayed stats snapshot */
  startedAt: number
  /** a --deploy run, which shows its delivery stages in the pipeline */
  deploy: boolean
}

export const PHASES = ["plan", "branch", "build", "finished"] as const

/** The --deploy delivery stages, as the pipeline groups them. */
export const DEPLOY_PHASES = ["criteria", "pr", "review", "merge", "deploy", "verify"] as const
const DEPLOY_STAGE_CHIP: Record<string, string> = {
  built: "criteria",
  dev_checks: "criteria",
  accepted: "pr",
  reviewing: "review",
  revising: "review",
  merging: "merge",
  deploying: "deploy",
  verifying: "verify",
}

/** The Definition of Done gates, in the order a --deploy run decides them. */
export const DOD_GATES = ["tickets", "criteria_tests", "review", "merge", "deploy", "criteria_dev"]

export function phasesFor(state: ViewState): string[] {
  return state.deploy ? ["plan", "branch", "build", ...DEPLOY_PHASES, "finished"] : [...PHASES]
}

/** Appended to the output pane by the event fold, not by the renderer. */
export interface Applied {
  output: string
  boardChanged: boolean
}

export function initialState(now: number = Date.now()): ViewState {
  return {
    issue: "",
    issueRef: "",
    phase: "plan",
    branch: "",
    tickets: [],
    stopMessage: "",
    finished: false,
    summary: null,
    stats: { calls: 0, inputTokens: 0, outputTokens: 0, nanoAiu: null, unknownCostCalls: 0 },
    currentRole: null,
    callStartedAt: null,
    startedAt: now,
    deploy: false,
  }
}

function costIsComplete(usage: Record<string, any> | undefined): boolean | null {
  if (!usage || Object.keys(usage).length === 0) return null
  if ("cost_complete" in usage) return Boolean(usage.cost_complete)
  return usage.nano_aiu === undefined || usage.nano_aiu === null ? null : true
}

/**
 * Fold one event into `state`. Returns any text the output pane should append
 * and whether the board, banner or summary need redrawing.
 */
function foldArtefacts(raw: unknown, prUrl: string): Artefacts {
  const a = raw as Record<string, any> | null | undefined
  if (!a) return { files: [], commits: [], prUrl }
  return {
    files: (a.files ?? []) as string[],
    commits: ((a.commits ?? []) as Record<string, any>[]).map((c) => ({
      sha: String(c.sha ?? ""),
      ticketId: c.ticket_id,
      title: String(c.title ?? ""),
      files: (c.files ?? []) as string[],
    })),
    prUrl: String(a.pr_url ?? prUrl),
  }
}

function foldBlockedTickets(raw: unknown): BlockedTicket[] {
  return ((raw ?? []) as Record<string, any>[]).map((b) => ({
    id: b.id,
    title: String(b.title ?? ""),
    stage: String(b.stage ?? ""),
    reason: String(b.reason ?? ""),
    causes: ((b.causes ?? []) as unknown[]).map(String),
  }))
}

function foldWorktreeState(raw: unknown, fallback: WorktreeState): WorktreeState {
  const w = raw as Record<string, any> | null | undefined
  if (!w) return fallback
  return {
    path: String(w.path ?? fallback.path),
    branch: String(w.branch ?? fallback.branch),
    head: String(w.head ?? ""),
    dirty: Boolean(w.dirty),
    uncommitted: (w.uncommitted ?? []) as string[],
  }
}

export function applyEvent(
  state: ViewState,
  event: RunEvent,
  now: number = Date.now(),
): Applied {
  const p = event.payload ?? {}
  let output = ""
  let boardChanged = false

  switch (event.kind) {
    case "run_started":
      state.issue = String(p.title ?? "")
      state.issueRef = String(p.issue_ref ?? "")
      boardChanged = true
      break
    case "phase":
      state.phase = String(p.name ?? state.phase)
      if (state.phase in DEPLOY_STAGE_CHIP) state.deploy = true
      boardChanged = true
      break
    case "stop_requested":
      state.stopMessage = String(p.message ?? "")
      boardChanged = true
      break
    case "tickets_updated":
      state.tickets = (p.tickets ?? []) as Ticket[]
      boardChanged = true
      break
    case "agent_call_started":
      state.stats.calls += 1
      state.currentRole = p.role ? String(p.role) : null
      state.callStartedAt = now
      output = `\n━━ ${p.role ?? "agent"} (${p.session ?? "session"}) ━━\n`
      boardChanged = true
      break
    case "agent_output":
      output = String(p.chunk ?? "")
      break
    case "agent_call_finished": {
      state.currentRole = null
      state.callStartedAt = null
      const usage = (p.usage ?? {}) as Record<string, any>
      state.stats.inputTokens += Number(usage.input_tokens ?? 0)
      state.stats.outputTokens += Number(usage.output_tokens ?? 0)
      if (usage.nano_aiu !== undefined && usage.nano_aiu !== null) {
        state.stats.nanoAiu = (state.stats.nanoAiu ?? 0) + Number(usage.nano_aiu)
      }
      if (costIsComplete(usage) !== true) state.stats.unknownCostCalls += 1
      output = `\n── done in ${p.elapsed ?? "?"}s ──\n`
      boardChanged = true
      break
    }
    case "ticket_blocked":
      output = `\n⚠ BLOCKED: ${p.reason ?? ""}\n`
      boardChanged = true
      break
    case "run_finished":
      state.phase = "finished"
      state.branch = String(p.branch ?? state.branch)
      state.finished = true
      state.currentRole = null
      state.callStartedAt = null
      state.summary = {
        done: Number(p.done ?? 0),
        blocked: Number(p.blocked ?? 0),
        branch: state.branch,
        worktree: String(p.worktree ?? ""),
        prUrl: String(p.pr_url ?? ""),
        usage: String(p.usage ?? ""),
        budget: String(p.budget ?? ""),
        budgetExhausted: Boolean(p.budget_exhausted),
        planOnly: Boolean(p.plan_only),
        stopped: Boolean(p.stopped),
        planTooLarge: Number(p.plan_too_large ?? 0),
        maxTickets: Number(p.max_tickets ?? 0),
        error: String(p.error ?? ""),
        artefacts: foldArtefacts(p.artefacts, String(p.pr_url ?? "")),
        worktreeState: foldWorktreeState(p.worktree_state, {
          path: String(p.worktree ?? ""),
          branch: state.branch,
          head: "",
          dirty: false,
          uncommitted: [],
        }),
        stateDir: String(p.state_dir ?? ""),
        blockedTickets: foldBlockedTickets(p.blocked_tickets),
        notes: ((p.notes ?? []) as unknown[]).map(String),
        deploy: Boolean(p.deploy),
        dodMet: Boolean(p.dod_met),
        dodFailedGate: String(p.dod_failed_gate ?? ""),
        gates: (p.gates ?? {}) as Record<string, string | null>,
      }
      if (p.deploy) state.deploy = true
      boardChanged = true
      break
    case "stats_snapshot":
      // Replayed on reattach: the totals and the clock survive a closed display.
      state.stats = {
        calls: Number(p.calls ?? 0),
        inputTokens: Number(p.input_tokens ?? 0),
        outputTokens: Number(p.output_tokens ?? 0),
        nanoAiu: p.nano_aiu === undefined || p.nano_aiu === null ? null : Number(p.nano_aiu),
        unknownCostCalls: Number(p.unknown_cost_calls ?? 0),
      }
      state.startedAt = now - Number(p.run_elapsed ?? 0) * 1000
      boardChanged = true
      break
    default:
      break
  }
  return { output, boardChanged }
}

export function formatAiu(nanoAiu: number): string {
  return `${(nanoAiu / 1_000_000_000).toFixed(2)} AIU`
}

export function formatClock(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds))
  return `${Math.floor(whole / 60)}m${String(whole % 60).padStart(2, "0")}s`
}

export interface Chip {
  label: string
  state: "done" | "current" | "todo"
}

export function pipelineChips(state: ViewState): Chip[] {
  let reached = true
  const current = DEPLOY_STAGE_CHIP[state.phase] ?? state.phase
  return phasesFor(state).map((phase) => {
    if (phase === current) {
      reached = false
      return { label: phase, state: "current" as const }
    }
    return { label: phase, state: reached ? ("done" as const) : ("todo" as const) }
  })
}

export function statsLine(state: ViewState, now: number = Date.now()): string {
  const s = state.stats
  const parts = [
    `calls ${s.calls}`,
    `tokens in ${s.inputTokens.toLocaleString("en-US")} / out ${s.outputTokens.toLocaleString("en-US")}`,
  ]
  if (s.nanoAiu !== null) {
    parts.push(`credits ${s.unknownCostCalls ? "at least " : ""}${formatAiu(s.nanoAiu)}`)
  } else if (s.calls) {
    parts.push("credits unknown")
  }
  parts.push(`run ${formatClock((now - state.startedAt) / 1000)}`)
  if (state.currentRole) {
    const elapsed = state.callStartedAt === null ? 0 : Math.floor((now - state.callStartedAt) / 1000)
    parts.push(`${state.currentRole} working ${elapsed}s`)
  }
  return parts.join("  ·  ")
}

type SummaryCore = Omit<Summary, "artefacts" | "worktreeState" | "stateDir" | "blockedTickets" | "notes">

export function summaryOutcome(summary: SummaryCore): { text: string; tone: "ok" | "bad" | "plain" } {
  if (summary.error) return { text: "run aborted", tone: "bad" }
  if (summary.stopped) return { text: "stopped by user; work saved", tone: "plain" }
  if (summary.budgetExhausted) return { text: "stopped: credit budget exhausted", tone: "bad" }
  if (summary.planTooLarge) {
    return {
      text: `plan too large: ${summary.planTooLarge} tickets, max ${summary.maxTickets}; split the issue`,
      tone: "bad",
    }
  }
  if (summary.planOnly) return { text: "plan ready (no tickets executed)", tone: "plain" }
  if (summary.deploy) {
    return summary.dodMet
      ? { text: "definition of done met", tone: "ok" }
      : { text: `definition of done FAILED at ${summary.dodFailedGate || "tickets"}`, tone: "bad" }
  }
  if (summary.blocked) return { text: `${summary.blocked} blocked`, tone: "bad" }
  return { text: "all tickets done", tone: "ok" }
}

export function summaryLines(summary: SummaryCore): string[] {
  const lines = [`tickets done ${summary.done}  ·  blocked ${summary.blocked}`]
  if (summary.error) lines.push(summary.error.slice(0, 300))
  if (summary.branch) lines.push(`branch ${summary.branch}`)
  if (summary.worktree) lines.push(`worktree ${summary.worktree}`)
  if (summary.prUrl) lines.push(`pull request ${summary.prUrl}`)
  if (summary.usage) lines.push(summary.usage)
  if (summary.budget) lines.push(summary.budget)
  return lines
}

/** Why the run stopped short: each blocked ticket, its causes, and run-level notes. */
export function whyLines(summary: Summary): string[] {
  const lines: string[] = []
  // an aborted run has no blocked ticket to explain it, only the error
  if (summary.error) lines.push(`error ${summary.error.slice(0, 500)}`)
  for (const b of summary.blockedTickets) {
    lines.push(`ticket #${b.id} ${b.title}`)
    if (b.stage) lines.push(`stage ${b.stage}`)
    lines.push(`reason ${b.reason}`)
    for (const cause of b.causes) lines.push(`cause ${cause}`)
  }
  for (const note of summary.notes) lines.push(`note ${note}`)
  return lines
}

/** The run-time totals of a finished run, one label per line. */
export function metricsLines(state: ViewState, now: number = Date.now()): string[] {
  if (!state.summary) return []
  const s = state.stats
  return [
    `outcome ${summaryOutcome(state.summary).text}`,
    `duration ${formatClock((now - state.startedAt) / 1000)}`,
    `phases ${phasesFor(state).join(" → ")}`,
    `tickets done ${state.summary.done} · blocked ${state.summary.blocked}`,
    `model calls ${s.calls}`,
    `tokens in ${s.inputTokens.toLocaleString("en-US")} / out ${s.outputTokens.toLocaleString("en-US")}`,
    s.nanoAiu !== null ? `credits ${formatAiu(s.nanoAiu)}` : "credits unknown",
  ]
}

/** Each Definition of Done gate of a --deploy run and its result. */
export function gateLines(summary: Summary): string[] {
  if (!summary.deploy) return []
  const shown: Record<string, string> = { pass: "pass", fail: "FAILED" }
  return DOD_GATES.map((gate) => `gate ${gate} ${shown[summary.gates?.[gate] ?? ""] ?? "not reached"}`)
}

/** What the run produced: branch, pull request, commits and changed files. */
export function artefactLines(summary: Summary): string[] {
  const { commits, files } = summary.artefacts
  const lines: string[] = []
  if (summary.branch) lines.push(`branch ${summary.branch}`)
  const prUrl = summary.artefacts.prUrl || summary.prUrl
  if (prUrl) lines.push(`pull request ${prUrl}`)
  for (const c of commits) lines.push(`commit ${c.sha} #${c.ticketId} ${c.title}`)
  for (const path of files) lines.push(`changed ${path}`)
  if (!commits.length && !files.length) lines.push("no artefacts recorded")
  return lines
}

/** Where the work landed: the worktree, its head and anything uncommitted. */
export function worktreeLines(summary: Summary): string[] {
  const w = summary.worktreeState
  const lines = [`worktree ${w.path}`, `branch ${w.branch}`]
  if (w.head) lines.push(`head ${w.head}`)
  lines.push(`state ${w.dirty ? "dirty" : "clean"}`)
  for (const path of w.uncommitted) lines.push(`uncommitted ${path}`)
  return lines
}

/** The whole run, as one saveable Markdown report. */
export function summaryReport(state: ViewState, now: number = Date.now()): string {
  const summary = state.summary
  if (!summary) return ""
  const why = whyLines(summary)
  const gates = gateLines(summary)
  const sections: string[][] = [
    ...(gates.length ? [["## definition of done", ...gates]] : []),
    ...(why.length ? [["## why it stopped", ...why]] : []),
    ["## run metrics", ...metricsLines(state, now)],
    ["## artefacts", ...artefactLines(summary)],
    ["## worktree", ...worktreeLines(summary)],
  ]
  return [`# run summary — ${state.issueRef} ${state.issue}`, "", sections.map((s) => s.join("\n")).join("\n\n")].join("\n")
}

/** Keep the output pane bounded; the journal holds the full transcript. */
export function trimOutput(text: string, maxLines = 1000): string {
  const lines = text.split("\n")
  return lines.length <= maxLines ? text : lines.slice(lines.length - maxLines).join("\n")
}
