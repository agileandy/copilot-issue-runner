"""Ticket model and on-disk state store.

The local state file is the source of truth for the build/verify loop; GitHub
sub-issues (when enabled) are a mirror. State is saved after every transition
so a crashed or credit-capped run can resume where it stopped.
"""

import fnmatch
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath

from .storage import write_json

STATUSES = ("pending", "in_progress", "done", "blocked")
PHASES = ("tester", "refine_test", "coder", "verifier", "regression", "commit")
KINDS = ("tdd", "pre_pr")


DELIVERY_STAGES = (
    "built",
    "dev_checks",
    "accepted",
    "reviewing",
    "revising",
    "merging",
    "deploying",
    "verifying",
    "done",
)
DOD_GATES = ("tickets", "criteria_tests", "review", "merge", "deploy", "criteria_dev")


class StateError(RuntimeError):
    pass


_FILES_HEADING = re.compile(r"^##[ \t]+files[ \t]*\r?$", re.IGNORECASE | re.MULTILINE)
_NEXT_HEADING = re.compile(r"^## ", re.MULTILINE)
_BACKTICK_TOKEN = re.compile(r"`([^`\n]*)`")
_FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]+$")


def files_section(body: str) -> list[str] | None:
    """Paths listed under the issue body's `## Files` heading.

    None means the body has no such heading, or the heading lists no path,
    so no scope gate applies.
    """
    heading = _FILES_HEADING.search(body or "")
    if not heading:
        return None
    section = body[heading.end() :]
    next_heading = _NEXT_HEADING.search(section)
    if next_heading:
        section = section[: next_heading.start()]
    paths: list[str] = []
    for token in _BACKTICK_TOKEN.findall(section):
        path = token.strip().removeprefix("./")
        if path and path not in paths:
            paths.append(path)
    for word in _BACKTICK_TOKEN.sub(" ", section).split():
        word = word.lstrip("-*(\"'").rstrip(",;.):")
        if "/" not in word and not _FILE_EXTENSION.search(word):
            continue
        path = word.removeprefix("./")
        if path and path not in paths:
            paths.append(path)
    return paths or None


def _is_test_file(name: str) -> bool:
    return name.startswith("test_") or any(m in name for m in ("_test.", ".test.", ".spec."))


def _in_scope(path: str, pattern: str) -> bool:
    if fnmatch.fnmatch(path, pattern):
        return True
    if pattern.endswith("/") and path.startswith(pattern):
        return True
    p = PurePosixPath(path)
    if "/" not in pattern and fnmatch.fnmatch(p.name, pattern):
        return True
    return (
        not any(c in pattern for c in "*?[")
        and _is_test_file(p.name)
        and p.parent == PurePosixPath(pattern).parent
    )


def out_of_scope(paths: list[str], patterns: list[str]) -> list[str]:
    """The sorted paths that match none of the `## Files` patterns.

    A pattern without a '/' also matches a path's basename in any directory.
    A test file in the same directory as a listed non-glob path is in scope.
    A pattern ending in '/' covers every path beneath that directory.
    """
    return sorted(p for p in paths if not any(_in_scope(p, pat) for pat in patterns))


@dataclass
class Delivery:
    """Where a --deploy run is between "tickets built" and "deployed to Dev".

    `stage` is the next step to run. A failed step keeps its stage and records
    `failed_gate`, so re-running the same command retries that step.
    """

    stage: str = "built"
    failed_gate: str | None = None
    failed_reason: str | None = None
    gates: dict = field(default_factory=lambda: dict.fromkeys(DOD_GATES))
    criteria: list[dict] = field(default_factory=list)
    acceptance_round: int = 0
    pr_number: int | None = None
    head_sha: str | None = None
    review_round: int = 0
    review_rounds: list[dict] = field(default_factory=list)
    body_stale: bool = False  # the PR description misses a review round
    waiting_since: float | None = None  # when the wait for the current head began
    handled_threads: list[str] = field(default_factory=list)
    pending_replies: dict = field(default_factory=dict)  # thread ref -> reply, for an unpushed fix
    merge_attempts: int = 0
    merge_sha: str | None = None
    deploy_run_ids: list[int] = field(default_factory=list)
    dispatched: bool = False
    deployed_sha: str | None = None
    deployment_id: int | None = None
    closed_out: bool = False  # the issue is ticked, commented and closed

    def __post_init__(self) -> None:
        if self.stage not in DELIVERY_STAGES:
            raise ValueError(f"invalid delivery stage {self.stage!r}")
        unknown = set(self.gates) - set(DOD_GATES)
        if unknown:
            raise ValueError(f"unknown delivery gate(s) {sorted(unknown)}")
        self.gates = {gate: self.gates.get(gate) for gate in DOD_GATES}

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Delivery":
        return cls(**d)


@dataclass
class Ticket:
    id: int
    title: str
    description: str
    test_assertion: str
    files_hint: list[str] = field(default_factory=list)
    depends_on: list[int] = field(default_factory=list)
    criteria: list[str] = field(default_factory=list)  # acceptance criteria it proves
    _status: str = field(default="pending", repr=False)
    rounds: int = 0
    test_path: str | None = None
    github_issue: int | None = None
    blocked_reason: str | None = None
    # the phase the ticket was in when it blocked, or "dependencies"
    blocked_stage: str | None = None
    phase: str = "tester"
    test_snapshot: str | None = None
    test_hash: str | None = None
    code_feedback: str = ""
    test_feedback: str = ""
    already_satisfied: bool = False
    base_commit: str | None = None
    commit_token: str | None = None
    commit_sha: str | None = None
    changed_files: list[str] = field(default_factory=list)
    approved_digest: str | None = None
    approved_tree: str | None = None
    approved_index: str | None = None
    full_regression_tree: str | None = None
    kind: str = "tdd"
    pre_pr_command: str | None = None
    adopted_commits: list[str] = field(default_factory=list)
    plan_phase: int | None = None  # --plan-from-issue: the plan phase this task belongs to
    plan_task: str | None = None  # --plan-from-issue: the task's text, which finds its checkbox
    last_verdict: str = ""  # the verifier's last send-back, to spot a repeat

    def __post_init__(self) -> None:
        self.status = self._status
        if self.phase not in PHASES:
            raise ValueError(f"invalid ticket phase {self.phase!r}")
        if self.kind not in KINDS:
            raise ValueError(f"invalid ticket kind {self.kind!r}")

    @property
    def status(self) -> str:
        return self._status

    @status.setter
    def status(self, value: str) -> None:
        if value not in STATUSES:
            raise ValueError(f"invalid ticket status {value!r}; expected one of {STATUSES}")
        self._status = value

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = d.pop("_status")
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Ticket":
        d = dict(d)
        d["_status"] = d.pop("status", "pending")
        return cls(**d)


class TicketStore:
    def __init__(self, state_dir: Path, issue_ref: str):
        self.state_dir = Path(state_dir)
        self.issue_ref = issue_ref
        self.tickets: list[Ticket] = []
        self.branch: str | None = None
        self.plan_summary: str | None = None
        self.plan_fingerprint: str | None = None  # set when the tickets came from a plan issue
        self.plan_gates: list[list] = []  # [phase or None, command, status] for plan gates
        self.worktree: str | None = None
        self.source_repo: str | None = None
        self.pr_url: str = ""
        self.initial_head: str | None = None
        self.last_commit: str | None = None
        self.workspace_ready: bool = False
        self.delivery: Delivery | None = None
        self.pre_pr_rounds: list[dict] = []
        # not persisted: the issue body is re-read on resume
        self.scope_files: list[str] | None = None

    @property
    def state_file(self) -> Path:
        return self.state_dir / f"issue-{self.issue_ref}.json"

    def set_tickets(self, tickets: list[Ticket]) -> None:
        self.tickets = list(tickets)

    def plan_gate_map(self) -> dict:
        """(phase or None, command) -> "pass" | "fail" | "skipped" | "pending"."""
        return {(phase, command): status for phase, command, status in self.plan_gates}

    def pending(self) -> list[Ticket]:
        return [t for t in self.tickets if t.status in ("pending", "in_progress")]

    def _by_id(self) -> dict[int, Ticket]:
        return {t.id: t for t in self.tickets}

    def ready(self) -> list[Ticket]:
        """Pending tickets whose every dependency is done, in plan order.

        A ticket whose dependency is missing, blocked, or part of a cycle is
        never ready — the orchestrator blocks it explicitly rather than
        silently skipping it, so the run cannot deadlock.
        """
        by_id = self._by_id()
        return [
            t
            for t in self.pending()
            if all(dep in by_id and by_id[dep].status == "done" for dep in t.depends_on)
        ]

    def dependency_failure(self, ticket: Ticket) -> str | None:
        """A concrete, nameable reason this ticket can never run — or None."""
        by_id = self._by_id()
        for dep in ticket.depends_on:
            if dep not in by_id:
                return f"depends on unknown ticket {dep}"
            if by_id[dep].status == "blocked":
                return f"depends on ticket {dep} which is blocked"
        return None

    def unsatisfiable_reason(self, ticket: Ticket) -> str:
        return self.dependency_failure(ticket) or (
            "dependency cycle: no ordering of the remaining tickets can satisfy it"
        )

    def save(self) -> None:
        payload = {
            "version": 3,
            "issue_ref": self.issue_ref,
            "branch": self.branch,
            "plan_summary": self.plan_summary,
            "plan_fingerprint": self.plan_fingerprint,
            "plan_gates": self.plan_gates,
            "worktree": self.worktree,
            "source_repo": self.source_repo,
            "pr_url": self.pr_url,
            "initial_head": self.initial_head,
            "last_commit": self.last_commit,
            "workspace_ready": self.workspace_ready,
            "tickets": [t.to_dict() for t in self.tickets],
            "delivery": self.delivery.to_dict() if self.delivery else None,
        }
        if self.pre_pr_rounds:
            payload["pre_pr_rounds"] = self.pre_pr_rounds
        try:
            write_json(self.state_file, payload)
        except OSError as e:
            raise StateError(f"could not save state {self.state_file}: {e}") from e

    def load(self) -> bool:
        if not self.state_file.exists():
            return False
        try:
            payload = json.loads(self.state_file.read_text())
            if not isinstance(payload, dict) or payload.get("version", 1) not in (1, 2, 3):
                raise ValueError("unsupported state format")
            if str(payload.get("issue_ref")) != self.issue_ref:
                raise ValueError("state belongs to a different issue")
            tickets = [Ticket.from_dict(d) for d in payload["tickets"]]
            if len({t.id for t in tickets}) != len(tickets):
                raise ValueError("duplicate ticket IDs")
            raw_delivery = payload.get("delivery")
            delivery = Delivery.from_dict(raw_delivery) if raw_delivery else None
        except (OSError, ValueError, TypeError, KeyError) as e:
            raise StateError(
                f"cannot resume from {self.state_file}: {e}; the state file was not changed"
            ) from e
        self.branch = payload.get("branch")
        self.plan_summary = payload.get("plan_summary")
        self.plan_fingerprint = payload.get("plan_fingerprint")
        self.plan_gates = payload.get("plan_gates", [])
        self.worktree = payload.get("worktree")
        self.source_repo = payload.get("source_repo")
        self.pr_url = payload.get("pr_url", "")
        self.initial_head = payload.get("initial_head")
        self.last_commit = payload.get("last_commit")
        self.workspace_ready = payload.get("workspace_ready", False)
        self.tickets = tickets
        self.delivery = delivery
        self.pre_pr_rounds = payload.get("pre_pr_rounds", [])
        return True
