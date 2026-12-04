"""Orchestrator: isolated workspace, saved plan, and checkpointed ticket phases.

Routing per ticket (Andy's spec):
  builder.tester (red enforced) -> builder.coder (green enforced) -> verifier
    refine_test -> back to tester (red not required: code exists) -> coder if red
    rework_code -> back to coder
    pass        -> deterministic regression gate (focused tests, or the full suite
                   when shared files changed) -> approved commit, ticket done
Unaccepted edits remain in the run workspace and never enter a later ticket.
"""

import base64
import hashlib
import logging
import os
import re
import signal
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from . import github_io, runsummary, toolchain
from .budget import BudgetExhausted, RunBudget
from .config import RunnerConfig
from .control import RunStopped, announce_stop
from .copilot import CopilotError
from .demo.seed import is_seed
from .events import emit, ticket_snapshot
from .github_io import GithubError
from .journal import Journal
from .phases import acceptance, delivery, devops, prepr
from .phases.build import (
    BuildError,
    CoderFailure,
    TestAlreadyPasses,
    coder_step,
    focused_test_command,
    resolve_test_path,
    run_test_command,
    run_tests,
    tester_step,
)
from .phases.devops import DevopsError
from .phases.plan import plan_step, plan_with_criteria
from .phases.verify import VerifyError, verify_step
from .testcmd import detect_regression_cmd, detect_test_cmd
from .tickets import (
    DOD_GATES,
    Delivery,
    StateError,
    Ticket,
    TicketStore,
    files_section,
    out_of_scope,
)
from .visual import render_flow

log = logging.getLogger("issue_runner")


@dataclass
class RunReport:
    branch: str = ""
    done: int = 0
    blocked: int = 0
    pr_url: str = ""
    budget_exhausted: bool = False
    usage_summary: str = ""
    budget_summary: str = ""
    worktree: str = ""
    plan_only: bool = False
    stopped: bool = False
    plan_too_large: int = 0  # the ticket count of a plan over max_tickets; nothing was built
    parent_in_progress: int | None = None
    details: list[str] = field(default_factory=list)
    deploy: bool = False  # a --deploy run, judged by its Definition of Done
    dod_met: bool = False
    dod_failed_gate: str | None = None
    gates: dict = field(default_factory=dict)  # Definition of Done gate -> "pass"|"fail"|None


class RegressionFailure(BuildError):
    pass


def _render_visual(
    cfg: RunnerConfig,
    *,
    plan: str | None = None,
    branch: str | None = None,
    tickets: list[Ticket] | None = None,
) -> None:
    if not cfg.visual or cfg.events is not None:
        # a live display draws the same state from the event stream; printing the
        # snapshot as well would scribble over the frame it owns
        return
    payload = {
        "plan": plan if plan is not None else "pending",
        "branch": branch if branch is not None else "pending",
        "tickets": [{"id": ticket.id, "status": ticket.status} for ticket in (tickets or [])],
    }
    print(render_flow(payload), flush=True)


def run_issue(
    cfg: RunnerConfig,
    client,
    issue: dict,
    state_dir: Path | None = None,
    plan_only: bool = False,
) -> RunReport:
    if is_seed(issue, cfg.repo):
        raise DevopsError("refusing to execute permanent seed #54; use --demo to create a clone")
    source = Path(cfg.repo_dir).resolve()
    if not source.is_dir():
        raise DevopsError(f"target repository directory does not exist: {source}")
    original_dir = cfg.repo_dir
    original_test_cmd = cfg.test_cmd
    client_config = getattr(client, "config", None)
    original_client_dir = client_config.repo_dir if client_config is not None else None
    if issue["number"]:
        issue_ref, branch_slug = str(issue["number"]), devops.slugify(issue["title"])
    else:
        issue_ref, branch_slug = devops.slugify(issue["title"], 20), ""
    branch_kind = devops.branch_kind(issue)
    state_dir = Path(state_dir) if state_dir is not None else source / ".issue-runner"
    if not state_dir.is_absolute():
        state_dir = source / state_dir
    state_dir = state_dir.resolve()
    store = TicketStore(state_dir, issue_ref=issue_ref)
    report = RunReport(plan_only=plan_only)
    try:
        with devops.state_lock(state_dir), ExitStack() as locks:
            if not plan_only:
                locks.enter_context(devops.repository_lock(source))
            try:
                store.load()
                if store.source_repo and Path(store.source_repo).resolve() != source:
                    raise StateError("saved state belongs to a different source repository")
                store.source_repo = str(source)
                if not plan_only:
                    branch = store.branch or devops.branch_name(issue_ref, branch_slug, branch_kind)
                    locks.enter_context(devops.branch_lock(source, branch))
                    _prepare_workspace(cfg, store, source, branch_slug, branch_kind)
                    _prepare_toolchain(cfg, source)
                    if client_config is not None:
                        client_config.repo_dir = cfg.repo_dir
                    report.branch = store.branch or ""
                    report.worktree = str(cfg.repo_dir)
                return _run_issue(cfg, client, issue, store, report, plan_only)
            except RunStopped:
                for ticket in store.tickets:
                    if ticket.status == "in_progress":
                        ticket.status = "pending"
                store.save()
                report.stopped = True
                report.done = sum(t.status == "done" for t in store.tickets)
                report.blocked = sum(t.status == "blocked" for t in store.tickets)
                report.details.append("run stopped by user; saved work can be resumed")
                emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))
                _emit_finished(cfg, client, report, store)
                return report
            except Exception as e:
                # never change the exception type: callers and tests match on
                # it. Carry the partial report so the CLI can still report the
                # branch, the worktree and any ticket already committed.
                _record_partial(cfg, store, report)
                _clear_parent_in_progress(cfg, report)
                e.report = report
                raise
            finally:
                _record_usage(client, state_dir, issue_ref, report)
    finally:
        cfg.repo_dir = original_dir
        cfg.test_cmd = original_test_cmd
        if client_config is not None:
            client_config.repo_dir = original_client_dir


def _record_partial(cfg: RunnerConfig, store: TicketStore, report: RunReport) -> None:
    """Fill a report with whatever the run achieved before it failed."""
    report.done = sum(t.status == "done" for t in store.tickets)
    report.blocked = sum(t.status == "blocked" for t in store.tickets)
    for ticket in store.tickets:
        if ticket.status == "done" and ticket.commit_sha:
            detail = f"ticket {ticket.id} done @ {ticket.commit_sha[:12]}: {ticket.title}"
            if detail not in report.details:
                report.details.append(detail)
    emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))


def _prepare_workspace(
    cfg: RunnerConfig,
    store: TicketStore,
    source: Path,
    branch_slug: str,
    branch_kind: str = "feature",
) -> None:
    for pattern in devops.DEFAULT_EXCLUDES:
        devops.ensure_excluded(source, pattern)
    if store.state_dir.is_relative_to(source):
        relative = store.state_dir.relative_to(source).as_posix()
        if relative == ".":
            raise StateError("runner state must not be stored at the repository root")
        devops.ensure_excluded(source, f"/{relative}/")

    if store.worktree:
        workspace = Path(store.worktree).resolve()
        if workspace != source and not workspace.is_relative_to(store.state_dir / "worktrees"):
            raise StateError("saved worktree is outside the runner-owned workspace directory")
        if not store.branch:
            raise StateError("saved worktree has no branch")
        if not store.workspace_ready:
            if not store.initial_head:
                raise StateError("pending workspace has no recorded base commit")
            if workspace == source:
                if devops.current_branch(source) != store.branch:
                    devops.create_branch(source, store.branch)
            else:
                devops.finish_worktree_creation(source, store.branch, workspace, store.initial_head)
            store.workspace_ready = True
            store.save()
        if (
            not workspace.is_dir()
            or devops.git_common_dir(workspace) != devops.git_common_dir(source)
            or devops.current_branch(workspace) != store.branch
        ):
            raise DevopsError("saved run worktree or branch is missing or was changed")
        if workspace != source:
            devops.require_clean(source)
        cfg.repo_dir = workspace
        return

    # Legacy state can resume in its original clean issue checkout, never by guessing
    # ownership of pre-existing dirty files.
    devops.require_clean(source)
    if store.branch:
        if devops.current_branch(source) != store.branch:
            raise StateError(
                f"legacy state expects branch {store.branch}; resume in its clean checkout"
            )
        store.worktree = str(source)
        store.workspace_ready = True
        store.initial_head = devops.head_commit(source)
        store.last_commit = store.initial_head
        store.save()
        return

    store.branch = devops.branch_name(store.issue_ref, branch_slug, branch_kind)
    if devops.branch_exists(source, store.branch):
        raise DevopsError(
            f"branch {store.branch} exists without matching run state; refusing to reuse it"
        )
    store.initial_head = devops.head_commit(source)
    store.last_commit = store.initial_head
    workspace = store.state_dir / "worktrees" / store.issue_ref if cfg.isolate_worktree else source
    store.worktree = str(workspace)
    store.save()
    if cfg.isolate_worktree:
        devops.create_worktree(source, store.branch, workspace)
    else:
        devops.create_branch(source, store.branch)
    store.workspace_ready = True
    store.save()
    cfg.repo_dir = workspace


def _prepare_toolchain(cfg: RunnerConfig, source: Path) -> None:
    """Install the run worktree's own dependencies, then point tests at them.

    Only a runner-owned worktree is provisioned: `--in-place` runs in a checkout
    the user prepared. `setup_cmd` replaces the discovered steps and runs even
    with `provision = false`, because setting it asks for it. Either way the
    worktree's code must come out untouched: provisioning may only write ignored
    paths. A detected test command is re-detected in the worktree so it names
    the worktree's environment, never the source checkout's.
    """
    workspace = Path(cfg.repo_dir).resolve()
    if workspace != source and (cfg.setup_cmd or cfg.provision):
        for pattern in toolchain.EXCLUDES:
            devops.ensure_excluded(source, pattern)
        before_paths = devops.changed_paths(workspace)
        before = devops.workspace_digest(workspace)
        try:
            if cfg.setup_cmd:
                toolchain.run_setup(workspace, cfg.setup_cmd, cfg.provision_timeout)
            else:
                commands = [
                    cfg.test_cmd,
                    cfg.regression_cmd or detect_regression_cmd(workspace) or "",
                ]
                toolchain.provision(workspace, commands, cfg.provision_timeout)
        except toolchain.ProvisionError as e:
            # a step that wrote code and then failed must not leave that code behind
            _refuse_provisioning_changes(workspace, before, before_paths, e)
            raise
        _refuse_provisioning_changes(workspace, before, before_paths)
    if cfg.test_cmd_detected:
        found = detect_test_cmd(workspace)
        if found.test_cmd != cfg.test_cmd:
            log.info("test_cmd for the run workspace: %s", found.test_cmd)
        cfg.test_cmd = found.test_cmd


def _refuse_provisioning_changes(
    workspace: Path, before: str, before_paths: list[str], error: Exception | None = None
) -> None:
    """Provisioning may only write ignored paths: undo anything else it wrote, then stop.

    Only files that were clean before provisioning are restored. A file an
    unfinished ticket had already changed cannot be told apart from setup's
    edit, so it is named and left for the user.
    """
    if devops.workspace_digest(workspace) == before:
        return
    stray = sorted(set(devops.changed_paths(workspace)) - set(before_paths))
    devops.discard_paths(workspace, stray)
    message = (
        f"provisioning changed files in the run worktree: {', '.join(stray[:10])}; "
        "it may only write ignored paths, so those changes were undone"
        if stray
        else "provisioning changed files an unfinished ticket had already changed; "
        "check them before re-running"
    )
    if error is not None:
        message = f"{error}\n{message}"
    raise toolchain.ProvisionError(message) from error


def _run_issue(
    cfg: RunnerConfig,
    client,
    issue: dict,
    store: TicketStore,
    report: RunReport,
    plan_only: bool,
) -> RunReport:
    issue_ref = store.issue_ref
    if report.worktree:
        log.info("run workspace: %s", report.worktree)
    emit(cfg.events, "run_started", issue_ref=issue_ref, title=issue["title"])
    _mark_parent_in_progress(cfg, issue, report)
    emit(cfg.events, "phase", name="plan")
    cfg.control.check()

    if store.tickets:
        _check_plan_unchanged(cfg, store, issue)
        log.info("resuming: %d tickets loaded from %s", len(store.tickets), store.state_file)
    else:
        _render_visual(cfg, plan="pending", branch="pending", tickets=[])
        where = None
        try:
            if cfg.plan_issue is not None:
                # the issue already holds the plan: no planner call
                summary = cfg.plan_issue.summary
                tickets = [Ticket.from_dict(t.to_dict()) for t in cfg.plan_issue.tickets]
            elif cfg.deploy and cfg.preflight is not None:
                summary, tickets, where = plan_with_criteria(
                    client, cfg, issue, cfg.preflight.criteria
                )
            else:
                summary, tickets = plan_step(client, cfg, issue)
        except BudgetExhausted as e:
            report.budget_exhausted = True
            report.details.append(f"planning did not start: {e}")
            _emit_finished(cfg, client, report, store)
            return report
        if cfg.max_tickets is not None and len(tickets) > cfg.max_tickets:
            # Too big for one PR: keep nothing, so the run never resumes this plan, and say how to split it
            report.plan_too_large = len(tickets)
            report.details.append(
                f"plan has {len(tickets)} tickets, over max_tickets {cfg.max_tickets}: split the issue into "
                f"issues of at most {cfg.max_tickets} tickets each and deliver those; nothing was built"
            )
            report.details.append(f"plan: {summary}")
            report.details += [f"ticket {t.id}: {t.title}" for t in tickets]
            _emit_finished(cfg, client, report, store)
            return report
        store.plan_summary = summary
        store.set_tickets(tickets)
        if cfg.plan_issue is not None:
            store.plan_fingerprint = cfg.plan_issue.fingerprint
            ticked = cfg.plan_issue.gates_ticked
            gates = [
                (phase, command)
                for phase, commands in sorted(cfg.plan_issue.phase_gates.items())
                for command in commands
            ] + [(None, command) for command in cfg.plan_issue.final_gates]
            store.plan_gates = [
                [phase, command, "pass" if (phase, command) in ticked else "pending"]
                for phase, command in gates
            ]
        if where is not None:
            store.delivery = Delivery(
                criteria=delivery.criteria_records(cfg.preflight.criteria, where, tickets)
            )
        store.save()
        _render_visual(cfg, plan="done", branch="pending", tickets=store.tickets)
        log.info("plan: %d tickets — %s", len(tickets), summary)
    emit(
        cfg.events,
        "tickets_updated",
        tickets=ticket_snapshot(store.tickets),
        summary=store.plan_summary,
    )
    cfg.control.check()

    _mirror_tickets(cfg, issue, store)

    if cfg.deploy and store.delivery and not plan_only:
        problem = acceptance.harness_problem(cfg, store.delivery.criteria)
        if problem:
            # fail before any ticket spends credits: Dev criteria could never be checked
            report.deploy = True
            report.dod_failed_gate = "criteria_dev"
            report.gates = {**dict.fromkeys(DOD_GATES), "criteria_dev": "fail"}
            report.details.append(f"definition of done FAILED at criteria_dev: {problem}")
            _emit_finished(cfg, client, report, store)
            return report

    report.done = sum(1 for t in store.tickets if t.status == "done")
    report.blocked = sum(1 for t in store.tickets if t.status == "blocked")
    report.pr_url = store.pr_url
    if plan_only:
        report.details.append("plan-only run; no tickets executed")
        for t in store.tickets:
            report.details.append(
                f"ticket {t.id} [{t.status}]: {t.title} — assert: {t.test_assertion}"
            )
        _emit_finished(cfg, client, report, store)
        return report

    if cfg.retry_blocked:
        for ticket in store.tickets:
            if ticket.status == "blocked":
                ticket.status = "pending"
                ticket.rounds = 0
                ticket.blocked_reason = None
                ticket.blocked_stage = None
                report.blocked -= 1
        store.save()

    emit(cfg.events, "phase", name="branch")
    _render_visual(cfg, plan="done", branch=store.branch, tickets=store.tickets)

    store.scope_files = files_section(issue.get("body") or "")
    while True:
        _build_tickets(cfg, client, store, report)

        if (
            report.done
            and not report.blocked
            and not store.pending()
            and not report.budget_exhausted
        ):
            devops.require_clean(cfg.repo_dir)
            if store.last_commit and devops.head_commit(cfg.repo_dir) != store.last_commit:
                raise DevopsError(
                    "run branch moved after its last accepted commit; refusing publication"
                )
            approved_head = devops.head_commit(cfg.repo_dir)
            done = [t for t in store.tickets if t.status == "done"]
            if not (
                done
                and done[-1].full_regression_tree
                and done[-1].full_regression_tree == devops.head_tree(cfg.repo_dir)
            ):
                _regression_gate(cfg)
            cfg.control.check()
            devops.require_clean(cfg.repo_dir)
            if (
                devops.head_commit(cfg.repo_dir) != approved_head
                or devops.current_branch(cfg.repo_dir) != store.branch
            ):
                raise DevopsError("regression command changed the run branch; refusing publication")
            if prepr.step(cfg, store, report):
                _mirror_tickets(cfg, issue, store)
                emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))
                continue
            if cfg.deploy:
                if delivery.run(cfg, client, issue, store, report) == delivery.MORE_TICKETS:
                    # acceptance planned tickets for unmet criteria: build them, then resume
                    _mirror_tickets(cfg, issue, store)
                    emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))
                    continue
            elif _plan_gates_pass(cfg, store, report, final=True):
                _open_pull_request(cfg, issue, store, report)
        elif cfg.deploy:
            report.deploy = True
            report.dod_failed_gate = "tickets"
            report.gates = {**dict.fromkeys(DOD_GATES), "tickets": "fail"}
            report.details.append("definition of done FAILED at tickets: not every ticket is done")
        break
    _emit_finished(cfg, client, report, store)
    return report


def _build_tickets(cfg: RunnerConfig, client, store: TicketStore, report: RunReport) -> None:
    """Run every ready ticket through test, code, verify, regression and commit."""
    emit(cfg.events, "phase", name="build")
    while True:
        cfg.control.check()
        if not _plan_gates_pass(cfg, store, report):
            break
        ready = _current_plan_phase(store, store.ready())
        if not ready:
            break
        unfinished = [t for t in store.tickets if t.base_commit and t.status != "done"]
        active = [t for t in unfinished if t.status != "blocked"]
        if len(unfinished) > 1:
            raise StateError("multiple tickets own unfinished changes; refusing ambiguous recovery")
        if unfinished and unfinished[0].status == "blocked" and devops.changed_paths(cfg.repo_dir):
            report.details.append(
                f"stopped: ticket {unfinished[0].id} is blocked and its unfinished changes are "
                f"in {cfg.repo_dir}; later tickets wait until it is fixed and re-run with "
                "--retry-blocked"
            )
            break
        next_ticket = active[0] if active else ready[0]
        if next_ticket not in ready:
            raise StateError("an unfinished ticket has unsatisfied dependencies")
        _process_ticket(cfg, client, store, next_ticket, report)
        if report.budget_exhausted:
            log.warning("run stopped: credit budget exhausted; re-run to resume")
            report.details.append("run stopped early: credit budget exhausted (state is resumable)")
            break

    if not report.budget_exhausted and not store.ready():
        _block_unsatisfiable(cfg, store, report)


def _current_plan_phase(store: TicketStore, ready: list[Ticket]) -> list[Ticket]:
    """For a plan issue, only the earliest unfinished phase may build.

    Plan tickets carry no dependencies, so without this a blocked phase 1
    ticket would let phase 2 build before phase 1 and its gate are done.
    """
    phases = [t.plan_phase for t in store.tickets if t.plan_phase is not None and t.status != "done"]
    if not phases:
        return ready
    current = min(phases)
    return [t for t in ready if t.plan_phase is None or t.plan_phase == current]


def _plan_gates_pass(
    cfg: RunnerConfig, store: TicketStore, report: RunReport, final: bool = False
) -> bool:
    """Run the plan's gates that are now due; False when one fails.

    A phase gate is due once every ticket of that phase and of every earlier
    phase is done. Final gates are due only when `final` is set, just before
    the pull request. The commands come from the issue body, so they run only
    with --run-plan-commands; otherwise they are recorded as not run.
    """
    if not store.plan_gates:
        return True
    phases = {t.plan_phase for t in store.tickets if t.plan_phase is not None}
    phases |= {phase for phase, _, _ in store.plan_gates if phase is not None}
    done_through = None
    for phase in sorted(phases):
        if any(t.status != "done" for t in store.tickets if t.plan_phase == phase):
            break
        done_through = phase
    changed = False
    ok = True
    for gate in store.plan_gates:
        phase, command, status = gate
        due = final if phase is None else done_through is not None and phase <= done_through
        if not due or status == "pass":
            continue
        where = "final gate" if phase is None else f"phase {phase} gate"
        if not cfg.run_plan_commands:
            if status == "fail":
                # a failed gate stays failed until it is run again and passes
                report.blocked += 1
                report.details.append(
                    f"{where} FAILED in an earlier run: {command}; "
                    "re-run with --run-plan-commands to retry it"
                )
                ok = False
                break
            if status != "skipped":
                gate[2] = "skipped"
                report.details.append(f"plan gate not run (no --run-plan-commands): {command}")
                changed = True
            continue
        passed, output = _run_plan_command(cfg, command)
        gate[2] = "pass" if passed else "fail"
        changed = True
        if passed:
            report.details.append(f"{where} passed: {command}")
            continue
        report.blocked += 1
        report.details.append(f"{where} FAILED: {command}" + (f" — {output}" if output else ""))
        ok = False
        break
    if changed:
        store.save()
        _sync_plan(cfg, store)
    return ok


def _run_plan_command(cfg: RunnerConfig, command: str) -> tuple[bool, str]:
    before = devops.changed_paths(cfg.repo_dir)
    head_before = devops.head_commit(cfg.repo_dir)
    branch_before = devops.current_branch(cfg.repo_dir)
    # its own process group, so a timeout stops everything the command started,
    # not just the shell, and nothing keeps changing the worktree afterwards
    proc = subprocess.Popen(
        ["sh", "-c", command],
        cwd=cfg.repo_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=cfg.test_timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the whole group already exited between the timeout and the kill
        proc.communicate()
        return False, f"timed out after {cfg.test_timeout_s}s"
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # background children left after a clean exit
        except (ProcessLookupError, PermissionError):
            pass  # no process is left in the group, so there is nothing to stop
    result = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    tail = (result.stdout + result.stderr).strip().splitlines()
    # a gate that commits, resets or switches branch would publish unverified history
    branch_after = devops.current_branch(cfg.repo_dir)
    if branch_after != branch_before:
        return False, f"changed the run branch: {branch_before or '(detached)'} -> {branch_after or '(detached)'}"
    head_after = devops.head_commit(cfg.repo_dir)
    if head_after != head_before:
        return False, f"changed the run branch: HEAD {head_before[:12]} -> {head_after[:12]}"
    left = sorted(set(devops.changed_paths(cfg.repo_dir)) - set(before))
    if left:
        # a passing command that changed the worktree would publish a branch without
        # those changes while reporting success
        return False, f"left changes in the worktree: {', '.join(left[:5])}"
    return result.returncode == 0, tail[-1][:200] if tail else ""


def _check_plan_unchanged(cfg: RunnerConfig, store: TicketStore, issue: dict) -> None:
    """A resume must build the plan it started with, never a mix of two plans."""
    current = cfg.plan_issue.fingerprint if cfg.plan_issue is not None else None
    if store.plan_fingerprint == current:
        return
    if current is None:
        raise StateError(
            f"issue #{issue['number']} was started with --plan-from-issue; re-run with it, "
            f"or delete {store.state_file} to plan afresh"
        )
    raise StateError(
        f"cannot resume issue #{issue['number']}: its plan changed since this run started "
        f"(plan fingerprint {store.plan_fingerprint or 'none'} is now {current}). "
        f"Restore the plan, or delete {store.state_file} to start over"
    )


def _sync_plan(cfg: RunnerConfig, store: TicketStore | None) -> None:
    """Mirror the run's state into the plan issue's checkboxes (--plan-from-issue).

    Best-effort like the other status lights: the runner's state stays the
    source of truth, and a plan that will not take the update never stops a run.
    """
    mirror = cfg.plan_mirror
    if mirror is None or store is None or not store.plan_fingerprint:
        return
    try:
        mirror.sync(store.tickets, store.plan_gate_map())
    except Exception:
        log.warning("could not update the plan issue's checkboxes", exc_info=True)


def _mirror_tickets(cfg: RunnerConfig, issue: dict, store: TicketStore) -> None:
    """Mirror tickets to the tracker; also backfills runs planned without a backend."""
    if not (cfg.tickets_backend and issue["number"]):
        _sync_plan(cfg, store)
        return
    for ticket in store.tickets:
        cfg.control.check()
        if ticket.github_issue is None:
            ticket.github_issue = cfg.tickets_backend.create(issue["number"], ticket)
            store.save()
            if ticket.status == "done":
                cfg.tickets_backend.close(ticket, "completed in an earlier run")
    store.save()
    _sync_plan(cfg, store)


def _pr_body(issue: dict, store: TicketStore, report: RunReport) -> str:
    # a plan issue stays open after the merge, as it does after an in-session plan-gh build
    keyword = "Refs" if store.plan_fingerprint else "Closes"
    lines = [f"{keyword} #{issue['number']}", ""]
    if store.plan_summary:
        lines += [store.plan_summary, ""]
    lines.append("### Tickets")
    for ticket in store.tickets:
        if ticket.status == "done":
            lines.append(f"- {ticket.id}. {ticket.title} — asserts `{ticket.test_assertion}`")
    findings = prepr.remaining(store)
    if findings:
        lines += ["", "### Remaining pre-PR findings"]
        for finding in findings:
            text_lines = prepr.finding_lines(finding)
            first = text_lines[0] if text_lines else ""
            lines.append(f"- `{finding['command']}`: {first}")
            lines.extend(f"  {line}" for line in text_lines[1:])
    lines += ["", f"Branch `{report.branch}`, opened by issue-runner. Co-authored with AI."]
    return "\n".join(lines)


def _open_pull_request(
    cfg: RunnerConfig, issue: dict, store: TicketStore, report: RunReport
) -> None:
    """Publish the branch and open a PR — only for a clean run on a known GitHub repo.

    A failure here never fails the run: the commits are already on the branch, so
    the reason is recorded in the report and the user can open the PR by hand.
    """
    if not cfg.open_pr or not cfg.repo or not issue["number"] or store.pr_url:
        return
    if report.blocked or not report.done or report.budget_exhausted:
        return
    keyword = "Refs" if store.plan_fingerprint else "Fixes"
    title = f"{keyword} #{issue['number']} — {issue['title']}"
    try:
        cfg.control.check()
        devops.push_branch(cfg.repo_dir, report.branch)
        cfg.control.check()
        report.pr_url = github_io.open_pull_request(
            cfg.repo, head=report.branch, title=title, body=_pr_body(issue, store, report)
        )
        store.pr_url = report.pr_url
        store.save()
    except (DevopsError, GithubError) as e:
        log.warning("pull request not opened: %s", e)
        report.details.append(f"pull request not opened: {e}")
        return
    report.details.append(f"pull request opened: {report.pr_url}")
    emit(cfg.events, "pull_request_opened", url=report.pr_url)


def _record_usage(client, state_dir: Path, issue_ref: str, report: RunReport) -> None:
    """Persist per-run accounting. Optional: fakes and stubs carry no ledger."""
    ledger = getattr(client, "usage", None)
    if ledger is None:
        return
    report.usage_summary = ledger.summary_line()
    try:
        ledger.save(state_dir, issue_ref)
    except OSError as e:
        log.warning("could not write the usage file: %s", e)


def _emit_finished(
    cfg: RunnerConfig, client, report: RunReport, store: TicketStore | None = None
) -> None:
    announce_stop(cfg)
    _clear_parent_in_progress(cfg, report)
    _sync_plan(cfg, store)
    ledger = getattr(client, "usage", None)
    if ledger is not None:
        report.usage_summary = ledger.summary_line()
    budget = getattr(client, "budget", None)
    if isinstance(budget, RunBudget) and (budget.limit is not None or not budget.cost_is_complete):
        report.budget_summary = budget.describe()
    emit(cfg.events, "phase", name="finished")
    try:
        worktree_state = devops.worktree_state(cfg.repo_dir)
    except DevopsError:
        # a broken git must never break the run; report what we already know
        worktree_state = {
            "path": report.worktree,
            "branch": report.branch,
            "head": "",
            "dirty": False,
            "uncommitted": [],
        }
    emit(
        cfg.events,
        "run_finished",
        done=report.done,
        blocked=report.blocked,
        branch=report.branch,
        worktree=report.worktree,
        worktree_state=worktree_state,
        pr_url=report.pr_url,
        usage=report.usage_summary,
        budget=report.budget_summary,
        budget_exhausted=report.budget_exhausted,
        deploy=report.deploy,
        dod_met=report.dod_met,
        dod_failed_gate=report.dod_failed_gate,
        gates=dict(store.delivery.gates) if store is not None and store.delivery else {},
        plan_only=report.plan_only,
        stopped=report.stopped,
        plan_too_large=report.plan_too_large,
        max_tickets=cfg.max_tickets,
        state_dir=str(store.state_dir) if store is not None else "",
        artefacts=(
            runsummary.artefacts(store)
            if store is not None
            else {"files": [], "commits": [], "pr_url": report.pr_url}
        ),
        blocked_tickets=runsummary.blocked(store) if store is not None else [],
        notes=runsummary.notes(report.details),
    )


def _block_unsatisfiable(cfg: RunnerConfig, store: TicketStore, report: RunReport) -> None:
    """Nothing is ready but tickets remain: their dependencies can never be met.

    Blocking each one explicitly (rather than leaving it pending) makes the
    failure visible in the report and the tracker, and keeps the run terminating.
    Tickets with a nameable cause are blocked first so a dependent cites the
    prerequisite that actually failed; only what is left over is a true cycle.
    """
    while True:
        remaining = store.pending()
        if not remaining:
            return
        nameable = [(t, store.dependency_failure(t)) for t in remaining]
        nameable = [(t, reason) for t, reason in nameable if reason]
        if not nameable:
            # a true cycle has no root cause; label every member the same way
            reasons = [(t, store.unsatisfiable_reason(t)) for t in remaining]
            for ticket, reason in reasons:
                _block(store, ticket, report, reason, cfg, stage="dependencies")
            return
        for ticket, reason in nameable:
            _block(store, ticket, report, reason, cfg, stage="dependencies")


def _process_ticket(
    cfg: RunnerConfig,
    client,
    store: TicketStore,
    ticket: Ticket,
    report: RunReport,
    journal: Journal | None = None,
) -> None:
    journal = journal or Journal(cfg.tickets_backend)
    if ticket.base_commit is None:
        devops.require_clean(cfg.repo_dir)
        head = devops.head_commit(cfg.repo_dir)
        if store.last_commit and head != store.last_commit:
            raise DevopsError(
                "run branch moved outside the runner; refusing to adopt unrelated work"
            )
        ticket.base_commit = head
        ticket.commit_token = uuid4().hex
    ticket.status = "in_progress"
    store.save()
    log.info("ticket %d: %s", ticket.id, ticket.title)
    emit(cfg.events, "ticket_started", ticket_id=ticket.id, title=ticket.title)
    _mark_in_progress(cfg, ticket)
    _sync_plan(cfg, store)
    if ticket.phase == "tester" and ticket.rounds == 0:
        # only on the ticket's first start: a resumed run must not repost the brief,
        # since the in-process duplicate guard is gone once the process restarts
        journal.post(ticket, "planner", "builder.tester", _brief_body(ticket, store), "brief")
    emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))
    try:
        while True:
            cfg.control.check()
            if devops.current_branch(cfg.repo_dir) != store.branch:
                raise DevopsError("the agent changed the run branch")
            if ticket.phase == "commit":
                recovered = devops.recover_commit(cfg.repo_dir, ticket)
                if recovered is not None:
                    _finish_ticket(cfg, store, ticket, report, recovered)
                    return
            head = devops.head_commit(cfg.repo_dir)
            if head != ticket.base_commit:
                adopted = devops.adopt_head(cfg.repo_dir, ticket.base_commit)
                ticket.base_commit = head
                store.last_commit = head
                ticket.adopted_commits.extend(adopted)
                store.save()
                continue

            if ticket.phase in ("tester", "refine_test"):
                refining = ticket.phase == "refine_test"
                ticket.already_satisfied = False
                try:
                    path = tester_step(
                        client,
                        cfg,
                        ticket,
                        feedback=ticket.test_feedback or None,
                        require_red=not refining,
                        journal=journal,
                    )
                except TestAlreadyPasses as e:
                    path = e.test_path
                    ticket.already_satisfied = True
                _snapshot_test(cfg, ticket, path)
                ticket.phase = "verifier" if ticket.already_satisfied else "coder"
                journal.post(
                    ticket,
                    "builder.tester",
                    "verifier" if ticket.already_satisfied else "builder.coder",
                    _test_body(ticket, path),
                    "test accepted",
                )
                ticket.code_feedback = ""
                ticket.test_feedback = ""
                store.save()
                continue

            if ticket.kind == "pre_pr" and ticket.phase == "coder":
                try:
                    prepr.fix_step(
                        client, cfg, ticket, feedback=ticket.code_feedback or None, journal=journal
                    )
                except CoderFailure as e:
                    # there is no tester to refine, so the coder gets the ticket back
                    cfg.control.check()
                    ticket.code_feedback = str(e)
                    ticket.phase = "coder"
                    journal.post(
                        ticket, "builder.coder", "harness", str(e), "pre-PR finding not fixed"
                    )
                    if not _hand_back(cfg, store, ticket, report, str(e), "coder"):
                        return
                    continue
                ticket.approved_digest = devops.workspace_digest(cfg.repo_dir)
                # an earlier ticket's fix may have cleared this finding already: the coder then
                # changed nothing, so there is nothing to commit and the ticket is still done
                ticket.already_satisfied = not devops.changed_paths(cfg.repo_dir)
                ticket.code_feedback = ""
                journal.post(
                    ticket, "builder.coder", "harness", "pre-PR finding gone", "pre-PR finding gone"
                )
                ticket.phase = "regression"
                store.save()
                continue

            if ticket.kind == "pre_pr" and ticket.phase == "regression":
                if devops.workspace_digest(cfg.repo_dir) != ticket.approved_digest:
                    raise BuildError("workspace changed after the pre-PR fix; refusing approval")
                try:
                    _regression_gate(cfg)
                except RegressionFailure as e:
                    cfg.control.check()
                    ticket.code_feedback = str(e)
                    ticket.phase = "coder"
                    journal.post(
                        ticket, "harness", "builder.coder", str(e), "regression suite failed"
                    )
                    if not _hand_back(cfg, store, ticket, report, str(e), "regression"):
                        return
                    continue
                if devops.workspace_digest(cfg.repo_dir) != ticket.approved_digest:
                    raise BuildError("regression command modified the workspace; changes retained")
                devops.approve_changes(cfg.repo_dir, ticket)
                ticket.phase = "commit"
                store.save()
                continue

            if ticket.kind == "pre_pr" and ticket.phase == "commit":
                sha = devops.commit_ticket(cfg.repo_dir, ticket, expected_branch=store.branch)
                _finish_ticket(cfg, store, ticket, report, sha)
                return

            test_path = _require_accepted_test(cfg, ticket)
            if ticket.phase == "coder":
                passed, _ = run_tests(cfg, test_path)
                if ticket.code_feedback or not passed:
                    try:
                        coder_step(
                            client,
                            cfg,
                            ticket,
                            test_path,
                            feedback=ticket.code_feedback or None,
                            journal=journal,
                        )
                    except CoderFailure as e:
                        # the spec may be the problem: let the tester repair it
                        # rather than losing the ticket to an unsatisfiable test
                        cfg.control.check()
                        ticket.test_feedback = str(e)
                        ticket.code_feedback = ""
                        ticket.phase = "refine_test"
                        journal.post(
                            ticket,
                            "builder.coder",
                            "builder.tester",
                            str(e),
                            "coder exhausted its retries — the spec may be wrong",
                        )
                        if not _hand_back(cfg, store, ticket, report, str(e), "coder"):
                            return
                        continue
                _require_accepted_test(cfg, ticket)
                ticket.phase = "verifier"
                ticket.code_feedback = ""
                journal.post(
                    ticket,
                    "builder.coder",
                    "verifier",
                    _code_body(cfg, test_path),
                    "implementation ready for review",
                )
                store.save()
                continue

            if ticket.phase == "verifier":
                harness_result = _harness_result(cfg, test_path)
                before = devops.workspace_digest(cfg.repo_dir)
                verdict = verify_step(
                    client,
                    cfg,
                    ticket,
                    test_path,
                    journal=journal,
                    harness_result=harness_result,
                    changes=_review_changes(cfg, ticket, test_path),
                )
                if devops.workspace_digest(cfg.repo_dir) != before:
                    raise BuildError("read-only verifier modified the workspace; changes retained")
                log.info(
                    "ticket %d verdict: %s (%s)",
                    ticket.id,
                    verdict.verdict,
                    "; ".join(verdict.reasons),
                )
                emit(
                    cfg.events,
                    "verdict",
                    ticket_id=ticket.id,
                    verdict=verdict.verdict,
                    reasons=verdict.reasons,
                )
                if verdict.verdict == "pass":
                    ticket.approved_digest = before
                    ticket.phase = "regression"
                    ticket.last_verdict = ""
                    if getattr(verdict, "advisory", None):
                        # kept for the human reviewer: advice the loop deliberately did not act on
                        note = f"ticket {ticket.id} advisory: " + "; ".join(verdict.advisory)
                        report.details.append(note[:400])
                    journal.post(
                        ticket,
                        "verifier",
                        "harness",
                        _verdict_body(verdict),
                        "pass — going to the regression gate",
                    )
                    store.save()
                    continue
                ticket.test_feedback = verdict.test_feedback
                ticket.code_feedback = verdict.code_feedback
                if verdict.verdict == ticket.last_verdict:
                    # the same send-back twice running: the fix may conflict with
                    # something outside the ticket, which retrying alone never resolves
                    note = REPEAT_NOTE.format(verdict=verdict.verdict)
                    if verdict.verdict == "refine_test":
                        ticket.test_feedback = f"{ticket.test_feedback}\n\n{note}".strip()
                    else:
                        ticket.code_feedback = f"{ticket.code_feedback}\n\n{note}".strip()
                ticket.last_verdict = verdict.verdict
                ticket.phase = "refine_test" if verdict.verdict == "refine_test" else "coder"
                journal.post(
                    ticket,
                    "verifier",
                    "builder.tester" if verdict.verdict == "refine_test" else "builder.coder",
                    _verdict_body(verdict),
                    verdict.verdict,
                )
                reason = f"last verdict {verdict.verdict}"
                if not _hand_back(cfg, store, ticket, report, reason, "verifier"):
                    return
                continue

            if ticket.phase == "regression":
                if devops.workspace_digest(cfg.repo_dir) != ticket.approved_digest:
                    raise BuildError("workspace changed after verification; refusing approval")
                full_run = False
                try:
                    changed = devops.changed_paths(cfg.repo_dir)
                    if store.scope_files is not None:
                        _scope_gate(cfg, store.scope_files, ticket, changed)
                    path_commands = (
                        _path_regression_commands(cfg, changed)
                        if cfg.ticket_regression == "shared"
                        else None
                    )
                    if cfg.ticket_regression == "full" or (
                        cfg.ticket_regression != "focused"
                        and not path_commands
                        and devops.shared_changes(cfg.repo_dir, changed, ticket.test_path)
                    ):
                        _regression_gate(cfg)
                        full_run = cfg.ticket_regression != "full"
                    elif path_commands:
                        _focused_gate(cfg, focused_test_command(cfg, ticket.test_path, changed))
                        for command in path_commands:
                            _focused_gate(cfg, command)
                    else:
                        _focused_gate(cfg, focused_test_command(cfg, ticket.test_path, changed))
                except RegressionFailure as e:
                    cfg.control.check()
                    ticket.code_feedback = str(e)
                    ticket.phase = "coder"
                    journal.post(
                        ticket, "harness", "builder.coder", str(e), "regression suite failed"
                    )
                    if not _hand_back(cfg, store, ticket, report, str(e), "regression"):
                        return
                    continue
                if devops.workspace_digest(cfg.repo_dir) != ticket.approved_digest:
                    raise BuildError("regression command modified the workspace; changes retained")
                devops.approve_changes(cfg.repo_dir, ticket)
                ticket.full_regression_tree = ticket.approved_tree if full_run else None
                ticket.phase = "commit"
                store.save()
                continue

            if ticket.phase == "commit":
                sha = devops.commit_ticket(cfg.repo_dir, ticket, expected_branch=store.branch)
                _finish_ticket(cfg, store, ticket, report, sha)
                return
    except BudgetExhausted as e:
        report.budget_exhausted = True
        ticket.status = "pending"
        store.save()
        report.details.append(f"ticket {ticket.id} paused before {ticket.phase}: {e}")
        emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))
    except (BuildError, CopilotError, VerifyError, DevopsError) as e:
        cfg.control.check()
        _block(store, ticket, report, str(e), cfg)


def _mark_in_progress(cfg: RunnerConfig, ticket: Ticket) -> None:
    """Show on the tracker that this sub-task is being worked on right now.

    Best-effort by design: this is a status light, and a tracker that will not
    take it is no reason to refuse to do the work.
    """
    backend = cfg.tickets_backend
    if not ticket.github_issue or backend is None or not hasattr(backend, "start"):
        return
    try:
        backend.start(ticket)
    except Exception:  # a status light must never stop the run
        log.warning("could not mark ticket %s in progress", ticket.id, exc_info=True)


def _mark_parent_in_progress(cfg: RunnerConfig, issue: dict, report: RunReport) -> None:
    """Show that the run owns the whole issue, for as long as the run lasts.

    Best-effort like the per-ticket light, and remembered on the report so
    every exit path can take it back down again.
    """
    backend = cfg.tickets_backend
    number = issue.get("number")
    if not number or backend is None or not hasattr(backend, "start_parent"):
        return
    try:
        backend.start_parent(number)
    except Exception:  # a status light must never stop the run
        log.warning("could not mark issue %s in progress", number, exc_info=True)
        return
    report.parent_in_progress = number


def _clear_parent_in_progress(cfg: RunnerConfig, report: RunReport) -> None:
    """Take the light back down: nothing is working this issue any more."""
    number = report.parent_in_progress
    backend = cfg.tickets_backend
    if not number or backend is None or not hasattr(backend, "finish_parent"):
        return
    report.parent_in_progress = None
    try:
        backend.finish_parent(number)
    except Exception:  # a status light must never stop the run
        log.warning("could not clear the in-progress mark on issue %s", number, exc_info=True)


def _brief_body(ticket: Ticket, store: TicketStore) -> str:
    """What the planner asked for — the brief every later role is judged against."""
    parts = [ticket.description.strip()]
    parts.append(f"**Single test assertion:** `{ticket.test_assertion}`")
    if ticket.files_hint:
        parts.append("**Files likely involved:** " + ", ".join(ticket.files_hint))
    if ticket.depends_on:
        parts.append("**Depends on:** " + ", ".join(f"ticket {d}" for d in ticket.depends_on))
    if store.branch:
        parts.append(f"Work happens on `{store.branch}`.")
    return "\n\n".join(p for p in parts if p)


def _test_body(ticket: Ticket, path: str) -> str:
    """The specification the coder must satisfy, and the proof it is a real one."""
    if ticket.already_satisfied:
        return (
            f"Accepted test: `{path}`\n\n"
            "It passes with no new code, so the behaviour may already exist. "
            "Sent straight to the verifier to arbitrate rather than to the coder."
        )
    return (
        f"Accepted test: `{path}`\n\n"
        "It was executed and observed to FAIL before any implementation exists, which is "
        "what makes it a specification rather than a claim. It is now frozen: the coder "
        "cannot edit it."
    )


def _code_body(cfg: RunnerConfig, test_path: str) -> str:
    """What the coder changed to turn the frozen test green."""
    try:
        changed = [p for p in devops.changed_paths(cfg.repo_dir) if p != test_path]
    except DevopsError:
        # this text is a record, never a gate: failing to list the files must
        # not cost a ticket that has already been proven green
        changed = []
    files = "\n".join(f"- `{p}`" for p in changed) if changed else "- (no source file changed)"
    return f"The frozen test `{test_path}` now passes.\n\nChanged:\n{files}"


def _verdict_body(verdict) -> str:
    """The verifier's reasoning, in the form the next agent has to act on."""
    parts = [f"Verdict: **{verdict.verdict}**"]
    if verdict.reasons:
        parts.append("\n".join(f"- {r}" for r in verdict.reasons))
    if verdict.test_feedback:
        parts.append(f"**For builder.tester:**\n{verdict.test_feedback}")
    if verdict.code_feedback:
        parts.append(f"**For builder.coder:**\n{verdict.code_feedback}")
    if getattr(verdict, "advisory", None):
        parts.append(
            "**Advisory (not blocking):**\n" + "\n".join(f"- {a}" for a in verdict.advisory)
        )
    return "\n\n".join(parts)


def _snapshot_test(cfg: RunnerConfig, ticket: Ticket, path: str) -> None:
    try:
        content = resolve_test_path(cfg, path).read_bytes()
    except OSError as e:
        raise BuildError(f"cannot snapshot accepted test {path}: {e}") from e
    ticket.test_path = path
    ticket.test_snapshot = base64.b64encode(content).decode("ascii")
    ticket.test_hash = hashlib.sha256(content).hexdigest()


def _require_accepted_test(cfg: RunnerConfig, ticket: Ticket) -> str:
    if ticket.test_path is None or ticket.test_snapshot is None or ticket.test_hash is None:
        raise StateError(f"ticket {ticket.id} has no accepted test snapshot for {ticket.phase}")
    try:
        original = base64.b64decode(ticket.test_snapshot, validate=True)
    except ValueError as e:
        raise StateError(f"ticket {ticket.id} has an invalid test snapshot") from e
    if hashlib.sha256(original).hexdigest() != ticket.test_hash:
        raise StateError(f"ticket {ticket.id} test snapshot checksum is invalid")
    path = resolve_test_path(cfg, ticket.test_path)
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != ticket.test_hash:
        raise BuildError(
            f"accepted test {ticket.test_path} changed outside the tester phase; "
            "no files were overwritten; restore the accepted artifact before retrying"
        )
    return ticket.test_path


def _scope_gate(cfg: RunnerConfig, patterns: list[str], ticket: Ticket, changed: list[str]) -> None:
    """Fail when the ticket's diff touches paths outside the issue's `## Files` section."""
    paths = set(changed)
    if ticket.adopted_commits:
        # the net change since the ticket began, so reverting a stray commit clears it
        start = devops.ticket_start(cfg.repo_dir, ticket.adopted_commits)
        paths = set(devops.net_change_since(cfg.repo_dir, start))
    paths.discard(ticket.test_path)
    outside = out_of_scope(sorted(paths), patterns)
    if outside:
        listing = "\n".join(f"- {p}" for p in outside)
        raise RegressionFailure(
            "scope gate failed: these paths are outside the issue's ## Files section; "
            f"revert them or justify them:\n{listing}"
        )


REPEAT_NOTE = (
    "This is the second {verdict} in a row for the same sub-task. If what the "
    "verifier asks for conflicts with an existing test or file outside this "
    "sub-task, resolve that conflict: update the conflicting test minimally when "
    "this sub-task deliberately changes the behaviour it pins, and say so in your notes."
)
# a test runner's own timeout: under heavy load a passing test can exceed it
_TIMEOUT = re.compile(r"timed out|timeout of \d+ ?ms|ETIMEDOUT", re.IGNORECASE)


def _harness_result(cfg: RunnerConfig, test_path: str) -> str:
    """The ticket's test, run by the harness, as the verifier's evidence."""
    try:
        passed, output = run_tests(cfg, test_path)
    except BuildError as e:
        return f"   could not run it ({e}); run it yourself"
    tail = "\n".join(f"   | {line}" for line in output.strip().splitlines()[-25:])
    return f"   result: {'PASSED' if passed else 'FAILED'}\n{tail}"


REVIEW_DIFF_LIMIT = 40_000  # characters of diff shown inline; beyond this the verifier reads it


def _review_changes(cfg: RunnerConfig, ticket: Ticket, test_path: str) -> str:
    """The change under review, inline, and any changed file the sub-task did not name."""
    changed = devops.changed_paths(cfg.repo_dir)
    named = {*ticket.files_hint, test_path}
    unnamed = [p for p in changed if p not in named]
    lines = [f"Changed files: {', '.join(changed) or 'none'}."]
    if unnamed:
        lines.append(
            "Changed files this sub-task does not name: "
            + ", ".join(unnamed)
            + ". Accept each only if this sub-task needs it. Moving work away from a file the "
            "sub-task names, to satisfy some other check, is a defect: return rework_code."
        )
    diff = devops.review_diff(cfg.repo_dir, changed)
    if len(diff) <= REVIEW_DIFF_LIMIT:
        lines.append(f"The full change (`git diff HEAD`, new files included):\n```diff\n{diff}\n```")
    else:
        lines.append(
            "The change is too large to show here: read it with `git diff HEAD`."
            if cfg.verifier_shell
            else "The change is too large to show here: read the changed files listed above."
        )
    return "\n".join(lines)


def _run_gate(cfg: RunnerConfig, command: str) -> tuple[bool, str]:
    """Run a gate command, once more if its only failure looks like a load timeout."""
    passed, output = run_test_command(cfg, command)
    if not passed and _TIMEOUT.search(output):
        log.warning("gate timed out under load; running it once more: %s", command)
        cfg.control.check()
        passed, output = run_test_command(cfg, command)
    return passed, output


def _regression_gate(cfg: RunnerConfig) -> None:
    cfg.control.check()
    command = cfg.regression_cmd or detect_regression_cmd(cfg.repo_dir)
    if not command:
        raise BuildError(
            "cannot detect a full regression command; set regression_cmd or --regression-cmd"
        )
    if "{test_path}" in command:
        raise BuildError("regression_cmd must run the suite without a {test_path} selector")
    try:
        passed, output = _run_gate(cfg, command)
    except BuildError:
        cfg.control.check()
        raise
    cfg.control.check()
    if not passed:
        raise RegressionFailure(
            f"regression gate failed; repair existing behaviour:\n{output[-3000:]}"
        )


def _path_regression_commands(cfg: RunnerConfig, changed: list[str]) -> list[str] | None:
    """The [ticket_regression_paths] commands covering every changed file, or None.

    None when no table is set, nothing changed, or any changed file falls outside
    every prefix: that ticket keeps the full-suite gate.
    """
    table = cfg.ticket_regression_paths
    if not table or not changed:
        return None
    commands: list[str] = []
    for path in changed:
        matched = [command for prefix, command in table.items() if path.startswith(prefix)]
        if not matched:
            return None
        commands += [c for c in matched if c not in commands]
    return commands


def _focused_gate(cfg: RunnerConfig, command: str) -> None:
    cfg.control.check()
    try:
        passed, output = _run_gate(cfg, command)
    except BuildError:
        cfg.control.check()
        raise
    cfg.control.check()
    if not passed:
        raise RegressionFailure(
            f"regression gate failed; repair existing behaviour:\n{output[-3000:]}"
        )


def _hand_back(
    cfg: RunnerConfig,
    store: TicketStore,
    ticket: Ticket,
    report: RunReport,
    reason: str,
    failed_stage: str,
) -> bool:
    """Count a hand-back; block the ticket once it exceeds max_rounds.

    `failed_stage` is the stage that failed. The ticket's phase already names
    the stage it was being sent back to, which is not where it stopped.
    """
    ticket.rounds += 1
    store.save()
    if ticket.rounds > cfg.max_rounds:
        reason = f"exceeded max_rounds={cfg.max_rounds}; {reason}"
        _block(store, ticket, report, reason, cfg, stage=failed_stage)
        return False
    return True


def _finish_ticket(
    cfg: RunnerConfig, store: TicketStore, ticket: Ticket, report: RunReport, sha: str
) -> None:
    ticket.commit_sha = sha
    ticket.status = "done"
    ticket.blocked_reason = None
    store.last_commit = sha
    store.save()
    report.done += 1
    note = "already satisfied by existing code; " if ticket.already_satisfied else ""
    report.details.append(f"ticket {ticket.id} done @ {sha[:12]}: {note}{ticket.title}")
    emit(cfg.events, "ticket_done", ticket_id=ticket.id, note=f"committed {sha[:12]}")
    emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))
    # deliberately the last thing that happens to this ticket: the work is
    # committed and proven, so the tracker is told it is done immediately
    # before the runner moves on to the next one
    if ticket.github_issue and cfg.tickets_backend:
        try:
            cfg.tickets_backend.close(ticket, f"{note}Done in {sha} on {store.branch}")
        except Exception:  # the commit already happened
            log.warning("could not close the sub-issue for ticket %s", ticket.id, exc_info=True)
            report.details.append(
                f"ticket {ticket.id} is committed at {sha[:12]} but its sub-issue "
                f"#{ticket.github_issue} could not be closed"
            )
    if cfg.plan_mirror is not None:
        _sync_plan(cfg, store)


def _block(
    store: TicketStore,
    ticket: Ticket,
    report: RunReport,
    reason: str,
    cfg: RunnerConfig = None,
    stage: str | None = None,
) -> None:
    ticket.status = "blocked"
    ticket.blocked_reason = reason
    ticket.blocked_stage = stage or ticket.phase
    if cfg is not None and ticket.base_commit and not devops.changed_paths(cfg.repo_dir):
        ticket.base_commit = None
    store.save()
    report.blocked += 1
    report.details.append(f"ticket {ticket.id} BLOCKED: {reason}")
    log.warning("ticket %d blocked: %s", ticket.id, reason)
    if cfg:
        emit(cfg.events, "ticket_blocked", ticket_id=ticket.id, reason=reason)
        emit(cfg.events, "tickets_updated", tickets=ticket_snapshot(store.tickets))
    backend = cfg.tickets_backend if cfg else None
    if ticket.github_issue and backend and hasattr(backend, "block"):
        backend.block(ticket, reason)
    if cfg is not None:
        _sync_plan(cfg, store)
