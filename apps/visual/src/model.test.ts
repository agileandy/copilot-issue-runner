import { expect, test } from "bun:test"
import {
  applyEvent,
  initialState,
  pipelineChips,
  statsLine,
  summaryLines,
  summaryOutcome,
  trimOutput,
} from "./model"
import * as model from "./model"

test("the pipeline marks the current phase and the phases already passed", () => {
  const state = initialState()
  applyEvent(state, { kind: "phase", payload: { name: "build" } })
  expect(pipelineChips(state)).toEqual([
    { label: "plan", state: "done" },
    { label: "branch", state: "done" },
    { label: "build", state: "current" },
    { label: "finished", state: "todo" },
  ])
})

test("agent calls accumulate calls, tokens and credits", () => {
  const state = initialState()
  applyEvent(state, { kind: "agent_call_started", payload: { role: "builder.coder" } })
  const finished = applyEvent(state, {
    kind: "agent_call_finished",
    payload: {
      role: "builder.coder",
      elapsed: 12,
      usage: { input_tokens: 41000, output_tokens: 2000, nano_aiu: 7_000_000_000 },
    },
  })
  expect(state.stats).toEqual({
    calls: 1,
    inputTokens: 41000,
    outputTokens: 2000,
    nanoAiu: 7_000_000_000,
    unknownCostCalls: 0,
  })
  expect(finished.output).toContain("done in 12s")
})

test("stats distinguish zero, unknown and partial costs", () => {
  const zero = initialState()
  zero.stats = { calls: 1, inputTokens: 0, outputTokens: 0, nanoAiu: 0, unknownCostCalls: 0 }
  expect(statsLine(zero, zero.startedAt)).toContain("0.00 AIU")

  const unknown = initialState()
  unknown.stats.calls = 1
  expect(statsLine(unknown, unknown.startedAt)).toContain("credits unknown")

  const partial = initialState()
  partial.stats = {
    calls: 1,
    inputTokens: 0,
    outputTokens: 0,
    nanoAiu: 7_000_000_000,
    unknownCostCalls: 1,
  }
  expect(statsLine(partial, partial.startedAt)).toContain("at least 7.00 AIU")
})

test("the stats line reports the run clock and the working role", () => {
  const state = initialState()
  applyEvent(state, { kind: "agent_call_started", payload: { role: "builder.coder" } }, 0)
  state.startedAt = 0
  const line = statsLine(state, 125_000)
  expect(line).toContain("calls 1")
  expect(line).toContain("2m05s")
  expect(line).toContain("builder.coder working 125s")
})

test("a replayed stats snapshot restores the totals and the run clock", () => {
  const state = initialState()
  applyEvent(
    state,
    {
      kind: "stats_snapshot",
      payload: {
        calls: 4,
        input_tokens: 10,
        output_tokens: 20,
        nano_aiu: 1_000_000_000,
        unknown_cost_calls: 0,
        run_elapsed: 90,
      },
    },
    100_000,
  )
  expect(state.stats.calls).toBe(4)
  expect(statsLine(state, 100_000)).toContain("1m30s")
})

test("a finished run keeps its outcome, links and usage", () => {
  const state = initialState()
  applyEvent(state, {
    kind: "run_finished",
    payload: {
      done: 3,
      blocked: 0,
      branch: "issue-9-x",
      pr_url: "https://x/pull/2",
      usage: "usage — calls: 4",
    },
  })
  expect(state.finished).toBe(true)
  expect(summaryOutcome(state.summary!)).toEqual({ text: "all tickets done", tone: "ok" })
  expect(summaryLines(state.summary!)).toContain("pull request https://x/pull/2")
  expect(summaryLines(state.summary!)).toContain("usage — calls: 4")
})

test("summary outcomes cover blocked, budget, plan-only and aborted runs", () => {
  const base = {
    done: 0,
    blocked: 0,
    branch: "",
    worktree: "",
    prUrl: "",
    usage: "",
    budget: "",
    budgetExhausted: false,
    planOnly: false,
    stopped: false,
    error: "",
  }
  expect(summaryOutcome({ ...base, blocked: 2 }).text).toBe("2 blocked")
  expect(summaryOutcome({ ...base, budgetExhausted: true }).text).toContain(
    "credit budget exhausted",
  )
  expect(summaryOutcome({ ...base, planOnly: true }).text).toContain("plan ready")
  expect(summaryOutcome({ ...base, planTooLarge: 20, maxTickets: 15 })).toEqual({
    text: "plan too large: 20 tickets, max 15; split the issue",
    tone: "bad",
  })
  expect(summaryOutcome({ ...base, error: "planner failed: no JSON" }).text).toBe("run aborted")
  expect(summaryLines({ ...base, error: "planner failed: no JSON" })).toContain(
    "planner failed: no JSON",
  )
})

test("streamed fragments concatenate and the pane stays bounded", () => {
  const state = initialState()
  const chunks = ["A streamed", " sentence", "."]
  let output = ""
  for (const chunk of chunks) {
    output += applyEvent(state, { kind: "agent_output", payload: { chunk } }).output
  }
  expect(output).toBe("A streamed sentence.")

  const long = Array.from({ length: 2005 }, (_, i) => `line-${i}`).join("\n")
  const trimmed = trimOutput(long, 1000)
  expect(trimmed.split("\n").length).toBe(1000)
  expect(trimmed.endsWith("line-2004")).toBe(true)
})

test("a blocked ticket keeps its full reason in the output", () => {
  const state = initialState()
  const reason = `${"failure details ".repeat(30)}END-OF-FAILURE`
  const applied = applyEvent(state, { kind: "ticket_blocked", payload: { reason } })
  expect(applied.output).toContain(reason)
})

test("a finished run folds its artefacts into the summary", () => {
  const state = initialState()
  applyEvent(state, {
    kind: "run_finished",
    payload: {
      done: 1,
      blocked: 0,
      branch: "issue-9-x",
      artefacts: {
        files: ["src/a.ts"],
        commits: [{ sha: "abc1234", ticket_id: 1, title: "add x", files: ["src/a.ts"] }],
        pr_url: "https://x/pull/2",
      },
    },
  })
  expect(state.summary!.artefacts.commits[0]).toEqual({
    sha: "abc1234",
    ticketId: 1,
    title: "add x",
    files: ["src/a.ts"],
  })
})

test("a finished run folds the worktree state into the summary", () => {
  const state = initialState()
  applyEvent(state, {
    kind: "run_finished",
    payload: {
      done: 1,
      blocked: 0,
      branch: "issue-9-x",
      worktree_state: {
        path: "/tmp/wt",
        branch: "issue-9-x",
        head: "abc1234",
        dirty: true,
        uncommitted: ["notes.md"],
      },
    },
  })
  expect(state.summary!.worktreeState).toEqual({
    path: "/tmp/wt",
    branch: "issue-9-x",
    head: "abc1234",
    dirty: true,
    uncommitted: ["notes.md"],
  })
})

test("the metrics section reports the run-time totals of a finished run", () => {
  const state = initialState(0)
  state.stats = {
    calls: 2,
    inputTokens: 41000,
    outputTokens: 2000,
    nanoAiu: 7_000_000_000,
    unknownCostCalls: 0,
  }
  applyEvent(state, {
    kind: "run_finished",
    payload: { done: 3, blocked: 0, branch: "issue-9-x" },
  })
  expect(model.metricsLines(state, 65_000)).toEqual([
    "outcome all tickets done",
    "duration 1m05s",
    "phases plan → branch → build → finished",
    "tickets done 3 · blocked 0",
    "model calls 2",
    "tokens in 41,000 / out 2,000",
    "credits 7.00 AIU",
  ])
})

test("the artefacts section lists the branch, pull request, commits and changed files", () => {
  const summary: model.Summary = {
    done: 1,
    blocked: 0,
    branch: "issue-9-x",
    worktree: "",
    prUrl: "https://x/pull/2",
    usage: "",
    budget: "",
    budgetExhausted: false,
    planOnly: false,
    stopped: false,
    error: "",
    artefacts: {
      files: ["src/a.ts", "tests/a.test.ts"],
      commits: [{ sha: "abc1234", ticketId: 1, title: "add x", files: ["src/a.ts"] }],
      prUrl: "https://x/pull/2",
    },
    worktreeState: { path: "", branch: "", head: "", dirty: false, uncommitted: [] },
    stateDir: "",
    blockedTickets: [],
    notes: [],
  }
  expect(model.artefactLines(summary)).toEqual([
    "branch issue-9-x",
    "pull request https://x/pull/2",
    "commit abc1234 #1 add x",
    "changed src/a.ts",
    "changed tests/a.test.ts",
  ])
})

test("the worktree section reports the path, branch, head, state and uncommitted files", () => {
  const summary: model.Summary = {
    done: 1,
    blocked: 0,
    branch: "issue-9-x",
    worktree: "/tmp/wt",
    prUrl: "",
    usage: "",
    budget: "",
    budgetExhausted: false,
    planOnly: false,
    stopped: false,
    error: "",
    artefacts: { files: [], commits: [], prUrl: "" },
    worktreeState: {
      path: "/tmp/wt",
      branch: "issue-9-x",
      head: "abc1234",
      dirty: true,
      uncommitted: ["notes.md"],
    },
    stateDir: "",
    blockedTickets: [],
    notes: [],
  }
  expect(model.worktreeLines(summary)).toEqual([
    "worktree /tmp/wt",
    "branch issue-9-x",
    "head abc1234",
    "state dirty",
    "uncommitted notes.md",
  ])
})

test("the summary report composes the metrics, artefacts and worktree sections", () => {
  const state = initialState(0)
  applyEvent(state, {
    kind: "run_started",
    payload: { title: "add x", issue_ref: "agileandy/copilot-issue-runner#9" },
  })
  applyEvent(state, {
    kind: "run_finished",
    payload: {
      done: 1,
      blocked: 0,
      branch: "issue-9-x",
      worktree: "/tmp/wt",
      pr_url: "https://x/pull/2",
      artefacts: {
        files: ["src/a.ts"],
        commits: [{ sha: "abc1234", ticket_id: 1, title: "add x", files: ["src/a.ts"] }],
        pr_url: "https://x/pull/2",
      },
      worktree_state: {
        path: "/tmp/wt",
        branch: "issue-9-x",
        head: "abc1234",
        dirty: false,
        uncommitted: [],
      },
    },
  })
  expect(
    model.summaryReport(state, 65_000).split("\n").filter((l) => l.startsWith("## ")),
  ).toEqual(["## run metrics", "## artefacts", "## worktree"])
})

test("the why section lists each blocked ticket, its causes and run notes", () => {
  const state = initialState(0)
  applyEvent(state, {
    kind: "run_finished",
    payload: {
      done: 0,
      blocked: 1,
      blocked_tickets: [
        {
          id: 1,
          title: "add config",
          stage: "full test-suite check",
          reason: "no usable test result from `pytest -q`",
          causes: ["ModuleNotFoundError: No module named 'openpyxl'"],
        },
      ],
      notes: ["no tickets started: re-run with --retry-blocked"],
    },
  })
  expect(model.whyLines(state.summary!)).toEqual([
    "ticket #1 add config",
    "stage full test-suite check",
    "reason no usable test result from `pytest -q`",
    "cause ModuleNotFoundError: No module named 'openpyxl'",
    "note no tickets started: re-run with --retry-blocked",
  ])
  expect(model.summaryReport(state, 0).split("\n").filter((l) => l.startsWith("## "))).toEqual([
    "## why it stopped",
    "## run metrics",
    "## artefacts",
    "## worktree",
  ])
})

test("an aborted run says why it stopped", () => {
  const state = initialState()
  applyEvent(state, {
    kind: "run_finished",
    payload: { done: 0, blocked: 0, error: "regression gate failed; repair existing behaviour" },
  })
  expect(model.whyLines(state.summary!)).toEqual(["error regression gate failed; repair existing behaviour"])
})

test("a --deploy run shows its delivery stages in the pipeline", () => {
  const state = initialState()
  applyEvent(state, { kind: "phase", payload: { name: "reviewing" } })
  expect(state.deploy).toBe(true)
  expect(pipelineChips(state).map((c) => `${c.label}:${c.state}`)).toEqual([
    "plan:done",
    "branch:done",
    "build:done",
    "criteria:done",
    "pr:done",
    "review:current",
    "merge:todo",
    "deploy:todo",
    "verify:todo",
    "finished:todo",
  ])
})

test("a --deploy run is judged by its Definition of Done", () => {
  const state = initialState()
  applyEvent(state, {
    kind: "run_finished",
    payload: {
      done: 2,
      blocked: 0,
      deploy: true,
      dod_met: false,
      dod_failed_gate: "review",
      gates: { tickets: "pass", criteria_tests: "pass", review: "fail" },
    },
  })
  const summary = state.summary!
  expect(summaryOutcome(summary)).toEqual({ text: "definition of done FAILED at review", tone: "bad" })
  expect(model.gateLines(summary)).toEqual([
    "gate tickets pass",
    "gate criteria_tests pass",
    "gate review FAILED",
    "gate merge not reached",
    "gate deploy not reached",
    "gate criteria_dev not reached",
  ])
  expect(model.summaryReport(state, 1_000)).toContain("## definition of done\ngate tickets pass")
  expect(model.metricsLines(state, 1_000)).toContain(
    "phases plan → branch → build → criteria → pr → review → merge → deploy → verify → finished",
  )

  summary.dodMet = true
  expect(summaryOutcome(summary)).toEqual({ text: "definition of done met", tone: "ok" })
})

test("a run without --deploy has no gate lines", () => {
  const state = initialState()
  applyEvent(state, { kind: "run_finished", payload: { done: 1, blocked: 0 } })
  expect(model.gateLines(state.summary!)).toEqual([])
  expect(state.deploy).toBe(false)
})
