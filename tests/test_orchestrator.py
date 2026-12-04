import json
import subprocess
import sys

import pytest

from issue_runner.config import RunnerConfig
from issue_runner.events import EventBus
from issue_runner.orchestrator import _render_visual, run_issue
from issue_runner.tickets import TicketStore
from issue_runner.visual import render_flow
from tests.conftest import FakeClient

ISSUE = {"number": 17, "title": "Add subtract", "body": "need it", "url": ""}


def plan_reply():
    return json.dumps(
        {
            "summary": "one ticket",
            "tickets": [
                {
                    "title": "subtract ints",
                    "description": "implement subtract",
                    "test_assertion": "subtract(5,3) == 2",
                }
            ],
        }
    )


def verdict(v, tf="make it stronger", cf="fix the code"):
    return json.dumps(
        {
            "verdict": v,
            "reasons": ["r"],
            "test_feedback": tf,
            "code_feedback": cf,
            "blocking": [{"requirement": "S2", "problem": "r"}] if v != "pass" else [],
        }
    )


def test_render_flow_snapshot_contract():
    assert (
        render_flow(
            {"plan": "done", "branch": "active", "tickets": [{"id": 1, "status": "pending"}]}
        )
        == "issue pipeline\nplan: done\n   ↓\nbranch: active\n   ↓\nper-ticket build/verify:\n  ticket #1: pending\n   ↓\ncommit: pending"
        and render_flow({"plan": "done", "branch": "active", "tickets": []})
        == "issue pipeline\nplan: done\n   ↓\nbranch: active\n   ↓\nper-ticket build/verify:\n  tickets: none\n   ↓\ncommit: pending"
    )


def test_the_snapshot_is_only_printed_when_no_display_is_attached(tmp_path, capsys):
    """Printing over the display's own frame is what a corrupt screen looks like."""
    cfg = RunnerConfig(repo_dir=tmp_path, visual=True)

    _render_visual(cfg, plan="done", branch="b", tickets=[])
    assert "issue pipeline" in capsys.readouterr().out

    cfg.events = EventBus()
    _render_visual(cfg, plan="done", branch="b", tickets=[])
    assert capsys.readouterr().out == ""


def test_render_flow_includes_ticket_id_in_snapshot():
    assert "ticket 1" in render_flow(
        {
            "plan": "done",
            "branch": "done",
            "tickets": [{"id": 1, "title": "subtract ints", "status": "in_progress"}],
        }
    )


@pytest.fixture
def git_repo(repo):
    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "runner@test.local")
    git("config", "user.name", "Runner Test")
    git("add", "-A")
    git("commit", "-m", "seed")
    return repo


def write_test(repo, content):
    return lambda: (repo / "test_sub.py").write_text(content)


def implement(repo):
    return lambda: (repo / "impl.py").write_text("code")


def test_happy_path_single_ticket(git_repo, cfg):
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1 and report.blocked == 0
    log = subprocess.run(
        ["git", "log", "--pretty=%s"], cwd=git_repo, capture_output=True, text=True, check=False
    ).stdout
    assert "subtract ints" in log
    roles = [c["role"] for c in client.calls]
    assert roles == ["planner", "builder.tester", "builder.coder", "verifier"]


def test_rework_code_loops_back_to_coder(git_repo, cfg):
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("rework_code"), None),
            ("reworked", None),  # coder again; still green via impl.py
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1
    roles = [c["role"] for c in client.calls]
    assert roles == [
        "planner",
        "builder.tester",
        "builder.coder",
        "verifier",
        "builder.coder",
        "verifier",
    ]
    # the verifier's code feedback must reach the coder
    assert "fix the code" in client.calls[4]["prompt"]


def test_refine_test_loops_back_to_tester(git_repo, cfg):
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("refine_test"), None),
            # refined test is green immediately (impl already exists) -> no coder call
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED # more")),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1
    roles = [c["role"] for c in client.calls]
    assert roles == [
        "planner",
        "builder.tester",
        "builder.coder",
        "verifier",
        "builder.tester",
        "verifier",
    ]
    assert "make it stronger" in client.calls[4]["prompt"]


def test_max_rounds_blocks_ticket(git_repo, cfg):
    # cfg.max_rounds == 2 -> initial verify + 2 hand-backs, then blocked
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("rework_code"), None),
            ("rework 1", None),
            (verdict("rework_code"), None),
            ("rework 2", None),
            (verdict("rework_code"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 0 and report.blocked == 1
    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert store.tickets[0].blocked_stage == "verifier"  # not "coder", its next stop


def test_resume_skips_planning(git_repo, cfg):
    first = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    assert run_issue(cfg, first, ISSUE, state_dir=git_repo / ".state").done == 1

    client = FakeClient([])  # no calls expected: plan skipped, no pending tickets
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1
    assert client.calls == []


def test_a_plan_over_max_tickets_stops_before_building_and_saves_no_tickets(git_repo, cfg):
    cfg.max_tickets = 1
    client = FakeClient([(two_ticket_plan(), None)])
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert (report.plan_too_large, report.done, report.blocked) == (2, 0, 0)
    assert len(client.calls) == 1  # the planner, and nothing after it
    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert store.tickets == []  # a re-run plans again
    shown = "\n".join(report.details)
    assert "split" in shown and "ticket 1: a" in shown and "ticket 2: b" in shown


def test_a_plan_at_max_tickets_is_built(git_repo, cfg):
    cfg.max_tickets = 1
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert (report.plan_too_large, report.done) == (0, 1)

def test_copilot_error_blocks_ticket_not_run(git_repo, cfg):
    from issue_runner.copilot import CopilotError

    class ExplodingClient(FakeClient):
        def run(self, prompt, role, read_only=False, session_name=None, resume=False):
            if role == "builder.tester":
                raise CopilotError("copilot timed out")
            return super().run(prompt, role, read_only, session_name)

    client = ExplodingClient([(plan_reply(), None)])
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.blocked == 1 and report.done == 0


class RecordingBackend:
    def __init__(self):
        self.created = []
        self.closed = []
        self.blocked = []
        self._next = 100

    def create(self, parent_number, ticket):
        self.created.append((parent_number, ticket.id))
        self._next += 1
        return self._next

    def close(self, ticket, comment):
        self.closed.append((ticket.id, comment))

    def block(self, ticket, reason):
        self.blocked.append((ticket.id, reason))


def test_backend_mirrors_tickets_and_closes_on_pass(git_repo, cfg):
    backend = RecordingBackend()
    cfg.tickets_backend = backend
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1
    assert backend.created == [(17, 1)]
    assert len(backend.closed) == 1
    assert backend.closed[0][0] == 1
    assert "Done in " in backend.closed[0][1]


def test_backend_backfills_on_resume(git_repo, cfg):
    from issue_runner.tickets import Ticket

    store = TicketStore(git_repo / ".state", issue_ref="17")
    mirrored = Ticket(id=1, title="a", description="d", test_assertion="x")
    mirrored.status = "done"
    mirrored.github_issue = 55
    unmirrored = Ticket(id=2, title="b", description="d", test_assertion="y")
    unmirrored.status = "done"
    store.set_tickets([mirrored, unmirrored])
    store.save()

    backend = RecordingBackend()
    cfg.tickets_backend = backend
    report = run_issue(cfg, FakeClient([]), ISSUE, state_dir=git_repo / ".state", plan_only=True)
    assert report.done == 2
    # only the unmirrored ticket gets a new Gitea issue
    assert backend.created == [(17, 2)]
    reloaded = TicketStore(git_repo / ".state", issue_ref="17")
    reloaded.load()
    assert reloaded.tickets[1].github_issue == 101
    # a backfilled ticket that is already done must not be left open in the tracker
    assert backend.closed == [(2, "completed in an earlier run")]


def already_green_script(git_repo):
    """Tester writes a green (already-satisfied) test on every attempt."""
    return [
        (plan_reply(), None),
        (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert PASS # v1")),
        (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert PASS # v2")),
    ]


def test_already_satisfied_ticket_arbitrated_done(git_repo, cfg):
    backend = RecordingBackend()
    cfg.tickets_backend = backend
    client = FakeClient([*already_green_script(git_repo), (verdict("pass"), None)])
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1 and report.blocked == 0
    roles = [c["role"] for c in client.calls]
    assert roles == ["planner", "builder.tester", "builder.tester", "verifier"]
    # the regression test the tester wrote gets committed
    log = subprocess.run(
        ["git", "log", "--pretty=%s"], cwd=git_repo, capture_output=True, text=True, check=False
    ).stdout
    assert "subtract ints" in log
    assert "already satisfied" in backend.closed[0][1]


def test_already_satisfied_hand_back_respects_round_limit(git_repo, cfg):
    backend = RecordingBackend()
    cfg.tickets_backend = backend
    cfg.max_rounds = 0
    client = FakeClient(
        [*already_green_script(git_repo), (verdict("refine_test", tf="test is a tautology"), None)]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.blocked == 1
    assert backend.blocked, "backend.block must be called with the reason"
    assert backend.blocked[0][0] == 1
    assert "max_rounds=0" in backend.blocked[0][1]
    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert store.tickets[0].test_feedback == "test is a tautology"


def test_initially_green_test_can_be_refined_to_expose_and_fix_a_real_bug(git_repo, cfg):
    from issue_runner.phases.build import run_tests
    from tests.hardening_support import git

    faulty = (
        "def within_range(text, lower, upper):\n"
        "    return [n for n in map(int, text.split(',')) if lower <= n < upper]\n"
    )
    (git_repo / "range_impl.py").write_text(faulty)
    git(git_repo, "add", "range_impl.py")
    git(git_repo, "commit", "-m", "test: seed incomplete inclusive range")
    cfg.test_cmd = f"{sys.executable} -m pytest {{test_path}} -q"
    cfg.regression_cmd = f"{sys.executable} -m pytest -q"
    cfg.tester_retries = 0
    weak = (
        "from range_impl import within_range\n\n"
        "def test_interior():\n"
        "    assert within_range('1,3,5', 2, 4) == [3]\n"
    )
    strong = weak + (
        "\ndef test_upper_endpoint():\n    assert within_range('1,3,4,5', 2, 4) == [3,4]\n"
    )
    plan = json.dumps(
        {
            "summary": "filter inclusive bounds",
            "tickets": [
                {
                    "title": "Filter inclusive bounds",
                    "description": "Both endpoints must be included",
                    "test_assertion": "within_range('1,3,5', 2, 4) == [3]",
                }
            ],
        }
    )

    def repair():
        assert run_tests(cfg, "test_range.py")[0] is False
        (git_repo / "range_impl.py").write_text(faulty.replace("n < upper", "n <= upper"))

    client = FakeClient(
        [
            (plan, None),
            (
                '{"test_path":"test_range.py"}',
                lambda: (git_repo / "test_range.py").write_text(weak),
            ),
            (verdict("refine_test", tf="include the upper bound"), None),
            (
                '{"test_path":"test_range.py"}',
                lambda: (git_repo / "test_range.py").write_text(strong),
            ),
            ("fixed", repair),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert (report.done, report.blocked) == (1, 0)
    assert [c["role"] for c in client.calls] == [
        "planner",
        "builder.tester",
        "verifier",
        "builder.tester",
        "builder.coder",
        "verifier",
    ]
    assert "include the upper bound" in client.calls[3]["prompt"]
    assert run_tests(cfg, "test_range.py")[0] is True
    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert store.tickets[0].rounds == 1
    assert store.tickets[0].already_satisfied is False


def test_initially_green_test_can_request_code_rework(git_repo, cfg):
    client = FakeClient(
        [
            *already_green_script(git_repo),
            (verdict("rework_code", cf="fix the missing behavior"), None),
            ("fixed", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert (report.done, report.blocked) == (1, 0)
    assert client.calls[-2]["role"] == "builder.coder"
    assert "fix the missing behavior" in client.calls[-2]["prompt"]


def test_retry_blocked_resets_and_reruns(git_repo, cfg):
    from issue_runner.tickets import Ticket

    store = TicketStore(git_repo / ".state", issue_ref="17")
    t = Ticket(id=1, title="subtract ints", description="d", test_assertion="a")
    t.status = "blocked"
    t.rounds = 3
    t.blocked_reason = "old reason"
    store.set_tickets([t])
    store.save()

    cfg.retry_blocked = True
    client = FakeClient(
        [
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1 and report.blocked == 0


class RecordingPullRequests:
    """Stands in for the gh CLI: records the push and the PR that would be opened."""

    def __init__(self):
        self.pushed = []
        self.created = []

    def push_branch(self, repo_dir, branch):
        self.pushed.append(branch)

    def open_pull_request(self, repo, head, title, body):
        self.created.append({"repo": repo, "head": head, "title": title, "body": body})
        return f"https://github.com/{repo}/pull/{len(self.created)}"


@pytest.fixture
def pull_requests(monkeypatch):
    from issue_runner import github_io
    from issue_runner.phases import devops

    fake = RecordingPullRequests()
    monkeypatch.setattr(devops, "push_branch", fake.push_branch)
    monkeypatch.setattr(github_io, "open_pull_request", fake.open_pull_request)
    return fake


def test_clean_run_opens_pull_request(git_repo, cfg, pull_requests):
    cfg.repo = "owner/repo"
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.blocked == 0
    assert pull_requests.pushed == [report.branch]
    created = pull_requests.created[0]
    assert created["repo"] == "owner/repo"
    assert created["head"] == report.branch
    assert "#17" in created["title"] and "Add subtract" in created["title"]
    assert "Closes #17" in created["body"]
    assert "subtract ints" in created["body"]
    assert report.pr_url.endswith("/pull/1")
    assert any("pull request" in line for line in report.details)


def test_blocked_run_does_not_open_pull_request(git_repo, cfg, pull_requests):
    cfg.repo = "owner/repo"
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("rework_code"), None),
            ("rework 1", None),
            (verdict("rework_code"), None),
            ("rework 2", None),
            (verdict("rework_code"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.blocked == 1
    assert pull_requests.created == []
    assert report.pr_url == ""


def test_open_pr_disabled_skips_pull_request(git_repo, cfg, pull_requests):
    cfg.repo = "owner/repo"
    cfg.open_pr = False
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1
    assert pull_requests.created == []


def test_plan_only_never_opens_pull_request(git_repo, cfg, pull_requests):
    cfg.repo = "owner/repo"
    client = FakeClient([(plan_reply(), None)])
    run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state", plan_only=True)
    assert pull_requests.created == [] and pull_requests.pushed == []


def test_push_failure_does_not_fail_the_run(git_repo, cfg, monkeypatch):
    from issue_runner.phases import devops
    from issue_runner.phases.devops import DevopsError

    def boom(repo_dir, branch):
        raise DevopsError("no origin remote")

    monkeypatch.setattr(devops, "push_branch", boom)
    cfg.repo = "owner/repo"
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1 and report.blocked == 0
    assert report.pr_url == ""
    assert any("no origin remote" in line for line in report.details)


def test_budget_exhaustion_stops_the_run_and_saves_resumable_state(git_repo, cfg):
    from issue_runner.budget import BudgetExhausted

    cfg.max_run_credits = 3

    class BudgetedClient(FakeClient):
        """Affords the plan and the first ticket's tester, then runs dry."""

        def __init__(self, script, allowance):
            super().__init__(script)
            self.allowance = allowance

        def run(self, prompt, role, read_only=False, session_name=None, resume=False):
            if len(self.calls) >= self.allowance:
                raise BudgetExhausted("run credit budget exhausted: 3/3 credits spent")
            return super().run(prompt, role, read_only, session_name)

    client = BudgetedClient(
        [
            (two_ticket_plan(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
        ],
        allowance=2,
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert report.budget_exhausted is True
    assert report.done == 0
    # the active phase and the untouched second ticket are both resumable
    assert len(client.calls) == 2
    store = TicketStore(git_repo / ".state", issue_ref="17")
    assert store.load()
    assert report.blocked == 0
    assert store.tickets[0].status == "pending"
    assert store.tickets[0].phase == "coder"
    assert store.tickets[0].test_path == "test_sub.py"
    assert store.tickets[0].blocked_reason is None
    assert store.tickets[1].status == "pending"


def test_budget_exhaustion_does_not_start_later_tickets(git_repo, cfg):
    from issue_runner.budget import BudgetExhausted

    class ImmediatelyBrokeClient(FakeClient):
        def run(self, prompt, role, read_only=False, session_name=None, resume=False):
            if role == "builder.tester":
                raise BudgetExhausted("run credit budget exhausted")
            return super().run(prompt, role, read_only, session_name)

    client = ImmediatelyBrokeClient([(two_ticket_plan(), None)])
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.budget_exhausted is True
    assert report.blocked == 0, "a budget pause must not block either ticket"
    # the raising override never records, so only the plan call is logged: the
    # second ticket's tester was never even attempted
    assert [c["role"] for c in client.calls] == ["planner"]
    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert [t.status for t in store.tickets] == ["pending", "pending"]


def test_budget_exhaustion_skips_the_pull_request(git_repo, cfg, pull_requests):
    from issue_runner.budget import BudgetExhausted

    cfg.repo = "owner/repo"

    class BrokeClient(FakeClient):
        def run(self, prompt, role, read_only=False, session_name=None, resume=False):
            if role == "builder.tester":
                raise BudgetExhausted("run credit budget exhausted")
            return super().run(prompt, role, read_only, session_name)

    client = BrokeClient([(plan_reply(), None)])
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.budget_exhausted is True
    assert pull_requests.created == []


def two_ticket_plan():
    return json.dumps(
        {
            "summary": "two tickets",
            "tickets": [
                {"title": "a", "description": "d", "test_assertion": "a == 1"},
                {"title": "b", "description": "d", "test_assertion": "b == 2"},
            ],
        }
    )


def test_impossible_test_is_handed_back_to_the_tester_instead_of_blocking(git_repo, cfg):
    """Run 57: the tester wrote a test no code could satisfy, so the coder kept
    failing and the ticket died. The spec itself has to be repairable."""
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("no code written", None),
            ("still nothing", None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1 and report.blocked == 0
    assert [c["role"] for c in client.calls] == [
        "planner",
        "builder.tester",
        "builder.coder",
        "builder.coder",
        "builder.tester",
        "builder.coder",
        "verifier",
    ]
    assert "test still fails" in client.calls[4]["prompt"]


def test_a_coder_editing_the_test_hands_that_reason_to_the_tester(git_repo, cfg):
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("rewrote the spec", write_test(git_repo, "assert PASS")),
            ("rewrote it again", write_test(git_repo, "assert PASS")),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1 and report.blocked == 0
    refine_prompt = client.calls[4]["prompt"]
    assert "modified the test file" in refine_prompt


def test_coder_hand_back_respects_the_round_limit(git_repo, cfg):
    backend = RecordingBackend()
    cfg.tickets_backend = backend
    cfg.max_rounds = 0
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("no code written", None),
            ("still nothing", None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.blocked == 1 and report.done == 0
    assert "max_rounds=0" in backend.blocked[0][1]
    assert "builder.coder failed" in backend.blocked[0][1]


def test_an_aborted_run_still_reports_the_work_it_completed(git_repo, cfg):
    """Regression: an unexpected exception printed a bare error line, hiding the
    branch, the worktree and any ticket already committed."""

    plan = json.dumps(
        {
            "summary": "two tickets",
            "tickets": [
                {"title": "first", "description": "d1", "test_assertion": "a == 1"},
                {"title": "second", "description": "d2", "test_assertion": "b == 2"},
            ],
        }
    )

    def explode():
        raise AttributeError("'list' object has no attribute 'get'")

    client = FakeClient(
        [
            (plan, None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            ("unreachable", explode),
        ]
    )
    with pytest.raises(AttributeError) as excinfo:
        run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    report = excinfo.value.report
    assert report.done == 1, "the committed ticket must still be reported"
    assert report.branch, "the branch must be reported so the work can be found"
    assert "first" in " ".join(report.details)


def write_style(repo):
    return lambda: (repo / "style.py").write_text("x = 1\n")


def style_lint(outside, repo, message, fails_while_missing=True):
    """A pre-PR lint outside the repo that keys off the coder writing repo/style.py."""
    lint = outside / f"lint_{len(list(outside.iterdir()))}.py"
    negate = "not " if fails_while_missing else ""
    lint.write_text(
        "import pathlib, sys\n"
        f"if {negate}pathlib.Path({str(repo / 'style.py')!r}).exists():\n"
        f"    print({message!r})\n"
        "    sys.exit(1)\n"
    )
    return lint


def test_pre_pr_finding_becomes_a_fix_ticket_before_the_pull_request(
    git_repo, cfg, pull_requests, tmp_path_factory
):
    cfg.repo = "owner/repo"
    outside = tmp_path_factory.mktemp("prepr")
    lint = style_lint(outside, git_repo, "unused import")
    cfg.pre_pr.commands = [f"{sys.executable} {lint}"]
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            (json.dumps({"changed_files": ["style.py"], "notes": "fixed"}), write_style(git_repo)),
        ]
    )

    run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert (
        len(pull_requests.created),
        [(t.title, t.status) for t in store.tickets],
    ) == (1, [("subtract ints", "done"), ("Fix pre-PR finding: unused import", "done")])


def test_pre_pr_ticket_is_fixed_by_the_coder_without_tester_or_verifier(
    git_repo, cfg, pull_requests, tmp_path_factory
):
    cfg.repo = "owner/repo"
    outside = tmp_path_factory.mktemp("prepr")
    lint = outside / "lint.py"
    lint.write_text(
        "import pathlib, sys\n"
        f"if not pathlib.Path({str(git_repo / 'style.py')!r}).exists():\n"
        "    print('unused import')\n"
        "    sys.exit(1)\n"
    )
    cfg.pre_pr.commands = [f"{sys.executable} {lint}"]
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            (json.dumps({"changed_files": [], "notes": "nothing"}), None),
            (
                json.dumps({"changed_files": ["style.py"], "notes": "fixed"}),
                lambda: (git_repo / "style.py").write_text("x = 1\n"),
            ),
        ]
    )

    run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert ([c["role"] for c in client.calls][4:], [t.status for t in store.tickets]) == (
        ["builder.coder", "builder.coder"],
        ["done", "done"],
    )


def test_run_summary_records_each_pre_pr_round(git_repo, cfg, pull_requests, tmp_path_factory):
    cfg.repo = "owner/repo"
    outside = tmp_path_factory.mktemp("prepr")
    lint = style_lint(outside, git_repo, "unused import")
    cfg.pre_pr.commands = [f"{sys.executable} {lint}"]
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            (json.dumps({"changed_files": ["style.py"], "notes": "fixed"}), write_style(git_repo)),
        ]
    )

    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    rounds = [d for d in report.details if d.startswith("pre-PR round ")]
    assert rounds == ["pre-PR round 1: 1 finding(s)", "pre-PR round 2: 0 finding(s)"]
    assert f"  {sys.executable} {lint}: unused import" in report.details



def test_pre_pr_stops_fixing_after_max_rounds_and_opens_the_pull_request(
    git_repo, cfg, pull_requests, tmp_path_factory
):
    from issue_runner.config import PrePrConfig

    cfg.repo = "owner/repo"
    outside = tmp_path_factory.mktemp("prepr")
    # the fix for round 1 surfaces a new finding that round 2 reports but does not fix
    fixed = style_lint(outside, git_repo, "unused import")
    introduced = style_lint(outside, git_repo, "still bad", fails_while_missing=False)
    cfg.pre_pr = PrePrConfig(
        commands=[f"{sys.executable} {fixed}", f"{sys.executable} {introduced}"], max_rounds=1
    )
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            (json.dumps({"changed_files": ["style.py"], "notes": "fixed"}), write_style(git_repo)),
        ]
    )

    run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert (
        len(pull_requests.created),
        [(t.title, t.status) for t in store.tickets if t.kind == "pre_pr"],
        len(store.pre_pr_rounds),
    ) == (1, [("Fix pre-PR finding: unused import", "done")], 2)


def test_pull_request_body_lists_remaining_pre_pr_findings(
    git_repo, cfg, pull_requests, tmp_path_factory
):
    from issue_runner.config import PrePrConfig

    cfg.repo = "owner/repo"
    outside = tmp_path_factory.mktemp("prepr")
    # the fix for round 1 surfaces a new finding that round 2 reports but does not fix
    fixed = style_lint(outside, git_repo, "unused import")
    introduced = style_lint(outside, git_repo, "still bad", fails_while_missing=False)
    cfg.pre_pr = PrePrConfig(
        commands=[f"{sys.executable} {fixed}", f"{sys.executable} {introduced}"], max_rounds=1
    )
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            (json.dumps({"changed_files": ["style.py"], "notes": "fixed"}), write_style(git_repo)),
        ]
    )

    run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    body = pull_requests.created[0]["body"]
    _, heading, after = body.partition("### Remaining pre-PR findings")
    assert heading and any("still bad" in line for line in after.splitlines())


def test_pr_body_lists_every_line_of_a_remaining_pre_pr_finding(tmp_path):
    from issue_runner import orchestrator

    store = TicketStore(tmp_path / ".state", issue_ref="17")
    store.pre_pr_rounds = [
        {
            "round": 1,
            "findings": [{"command": "gh-code-quality", "text": "a.py:1 x\nb.py:2 y\nc.py:3 z"}],
        }
    ]

    body = orchestrator._pr_body(ISSUE, store, orchestrator.RunReport(branch="b"))

    _, _, after = body.partition("### Remaining pre-PR findings")
    assert all(line in after for line in ("a.py:1 x", "b.py:2 y", "c.py:3 z"))


def test_unset_pre_pr_records_no_rounds_and_no_findings_section(git_repo, cfg, pull_requests):
    cfg.repo = "owner/repo"
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )

    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    state = json.loads(TicketStore(git_repo / ".state", issue_ref="17").state_file.read_text())
    assert (
        not any(d.startswith("pre-PR") for d in report.details),
        "pre_pr_rounds" not in state,
        "### Remaining pre-PR findings" not in pull_requests.created[0]["body"],
    ) == (True, True, True)


def test_an_unfixed_pre_pr_ticket_is_handed_back_to_the_coder_until_max_rounds(
    git_repo, cfg, pull_requests, tmp_path_factory
):
    cfg.repo = "owner/repo"
    cfg.coder_retries = 0
    cfg.max_rounds = 1
    outside = tmp_path_factory.mktemp("prepr")
    lint = outside / "lint.py"
    lint.write_text("import sys\nprint('still bad')\nsys.exit(1)\n")
    cfg.pre_pr.commands = [f"{sys.executable} {lint}"]
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            (json.dumps({"changed_files": [], "notes": "nothing"}), None),
            (json.dumps({"changed_files": [], "notes": "nothing"}), None),
        ]
    )

    run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    ticket = next(t for t in store.tickets if t.kind == "pre_pr")
    assert (ticket.status, ticket.blocked_stage, "max_rounds=1" in (ticket.blocked_reason or "")) == (
        "blocked",
        "coder",
        True,
    )


def test_a_pre_pr_ticket_whose_finding_an_earlier_fix_cleared_is_done_without_a_commit(
    git_repo, cfg, pull_requests, tmp_path_factory
):
    cfg.repo = "owner/repo"
    outside = tmp_path_factory.mktemp("prepr")
    unused_import = style_lint(outside, git_repo, "unused import")
    unused_variable = style_lint(outside, git_repo, "unused variable")
    cfg.pre_pr.commands = [
        f"{sys.executable} {unused_import}",
        f"{sys.executable} {unused_variable}",
    ]
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
            # writing style.py clears both findings, so the second ticket has nothing to change
            (json.dumps({"changed_files": ["style.py"], "notes": "fixed"}), write_style(git_repo)),
            (json.dumps({"changed_files": [], "notes": "already fixed"}), None),
        ]
    )

    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    fixes = [t for t in store.tickets if t.kind == "pre_pr"]
    log = subprocess.run(
        ["git", "log", "--pretty=%s"], cwd=git_repo, capture_output=True, text=True, check=False
    ).stdout
    assert (
        [(t.title, t.status, t.blocked_reason, t.already_satisfied) for t in fixes],
        report.blocked,
        log.count("Fix pre-PR finding"),
    ) == (
        [
            ("Fix pre-PR finding: unused import", "done", None, False),
            ("Fix pre-PR finding: unused variable", "done", None, True),
        ],
        0,
        1,
    )


def test_coder_commit_on_run_branch_is_adopted(git_repo, cfg):
    def implement_and_commit():
        (git_repo / "impl.py").write_text("code")
        subprocess.run(["git", "add", "impl.py"], cwd=git_repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "wip"], cwd=git_repo, check=True, capture_output=True
        )

    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement_and_commit),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert report.done == 1 and report.blocked == 0


def test_a_reset_that_drops_the_tickets_base_commit_blocks_with_a_named_reason(git_repo, cfg):
    (git_repo / "second.txt").write_text("second")
    subprocess.run(["git", "add", "second.txt"], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "second"], cwd=git_repo, check=True, capture_output=True)

    def reset_then_implement():
        subprocess.run(
            ["git", "reset", "--hard", "HEAD~1"], cwd=git_repo, check=True, capture_output=True
        )
        (git_repo / "impl.py").write_text("code")

    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", reset_then_implement),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    store = TicketStore(git_repo / ".state", issue_ref="17")
    assert store.load()
    assert (report.blocked, "dropped commits" in (store.tickets[0].blocked_reason or "")) == (
        1,
        True,
    )


def test_a_commit_missing_from_the_worktree_reflog_blocks_with_a_named_reason(git_repo, cfg):
    def implement_commit_and_expire_reflog():
        (git_repo / "impl.py").write_text("code")
        subprocess.run(["git", "add", "impl.py"], cwd=git_repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "wip"], cwd=git_repo, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "reflog", "expire", "--expire=now", "--all"],
            cwd=git_repo,
            check=True,
            capture_output=True,
        )

    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement_commit_and_expire_reflog),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    store = TicketStore(git_repo / ".state", issue_ref="17")
    assert store.load()
    assert (
        report.blocked,
        "not made in the run worktree" in (store.tickets[0].blocked_reason or ""),
    ) == (1, True)


def test_a_ticket_whose_whole_change_the_coder_committed_is_done(git_repo, cfg):
    def implement_and_commit_everything():
        (git_repo / "impl.py").write_text("code")
        subprocess.run(["git", "add", "-A"], cwd=git_repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "wip"], cwd=git_repo, check=True, capture_output=True
        )

    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement_and_commit_everything),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    assert (report.done, report.blocked) == (1, 0)


def test_a_diff_outside_the_issues_files_section_blocks_at_the_regression_gate(git_repo, cfg):
    def implement_with_extra():
        (git_repo / "impl.py").write_text("code")
        (git_repo / "extra.py").write_text("stray")

    issue = {**ISSUE, "body": "need it\n\n## Files\n\n`impl.py`"}
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
        ]
        + [("done", implement_with_extra), (verdict("pass"), None)] * (cfg.max_rounds + 2)
    )
    run_issue(cfg, client, issue, state_dir=git_repo / ".state")
    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    ticket = store.tickets[0]
    reason = ticket.blocked_reason or ""
    assert (ticket.status, ticket.blocked_stage, "## Files" in reason, "extra.py" in reason) == (
        "blocked",
        "regression",
        True,
        True,
    )


def test_a_fast_forward_onto_another_worktrees_commit_is_not_adopted(git_repo, cfg, tmp_path):
    def fast_forward_onto_foreign_work():
        other = tmp_path / "other-worktree"

        def git(*args, cwd=git_repo):
            return subprocess.run(
                ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
            )

        git("worktree", "add", "-q", "--detach", str(other), "HEAD")
        (other / "impl.py").write_text("foreign")
        git("add", "impl.py", cwd=other)
        git("commit", "-m", "foreign", cwd=other)
        git("merge", "--ff-only", git("rev-parse", "HEAD", cwd=other).stdout.strip())

    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", fast_forward_onto_foreign_work),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")
    store = TicketStore(git_repo / ".state", issue_ref="17")
    assert store.load()
    assert (
        report.blocked,
        "not made in the run worktree" in (store.tickets[0].blocked_reason or ""),
    ) == (1, True)


def test_reverting_a_committed_stray_file_clears_the_scope_gate(git_repo, cfg):
    def git(*args):
        subprocess.run(["git", *args], cwd=git_repo, check=True, capture_output=True)

    def implement_with_extra_committed():
        (git_repo / "impl.py").write_text("code")
        (git_repo / "extra.py").write_text("stray")
        git("add", "impl.py", "extra.py")
        git("commit", "-m", "wip")

    def remove_the_extra():
        git("rm", "-q", "extra.py")
        git("commit", "-m", "drop the stray file")

    issue = {**ISSUE, "body": "need it\n\n## Files\n\n`impl.py`"}
    client = FakeClient(
        [
            (plan_reply(), None),
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement_with_extra_committed),
            (verdict("pass"), None),
            ("done", remove_the_extra),
            (verdict("pass"), None),
        ]
    )
    report = run_issue(cfg, client, issue, state_dir=git_repo / ".state")
    assert (report.done, report.blocked) == (1, 0)


def plan_body(*tasks):
    lines = "\n".join(f"- [ ] {title} — assert: {assertion}" for title, assertion in tasks)
    return (
        "<!-- plan-gh:plan v1 -->\n## Implementation Phases\n\n### Phase 1: Maths · `idle`\n\n"
        f"#### 1. Build\n\n{lines}\n\n## Validation Commands\n\n- [ ] `true` — passes\n"
    )


def test_a_plan_issue_run_builds_its_tasks_without_a_planner_call(git_repo, cfg):
    from issue_runner import plan_issue

    cfg.plan_issue = plan_issue.parse(plan_body(("subtract ints", "subtract(5,3) == 2")))
    client = FakeClient(
        [
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )

    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert report.done == 1
    assert "planner" not in [c["role"] for c in client.calls]
    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert [(t.title, t.plan_phase) for t in store.tickets] == [("subtract ints", 1)]
    assert store.plan_fingerprint == cfg.plan_issue.fingerprint


def test_a_plan_issue_over_max_tickets_is_not_built(git_repo, cfg):
    from issue_runner import plan_issue

    cfg.max_tickets = 3
    cfg.plan_issue = plan_issue.parse(plan_body(*[(f"task {n}", f"f({n}) == {n}") for n in range(4)]))
    client = FakeClient([])

    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert (report.plan_too_large, report.done) == (4, 0)
    assert client.calls == []


def test_resuming_after_the_plan_changed_is_refused(git_repo, cfg):
    from issue_runner import plan_issue
    from issue_runner.tickets import StateError

    cfg.plan_issue = plan_issue.parse(plan_body(("subtract ints", "subtract(5,3) == 2")))
    run_issue(cfg, FakeClient([]), ISSUE, state_dir=git_repo / ".state", plan_only=True)
    started_with = cfg.plan_issue.fingerprint
    cfg.plan_issue = plan_issue.parse(plan_body(("subtract ints", "subtract(5,3) == 3")))

    with pytest.raises(StateError, match="plan fingerprint") as raised:
        run_issue(cfg, FakeClient([]), ISSUE, state_dir=git_repo / ".state", plan_only=True)

    assert started_with in str(raised.value)


def test_a_plan_issue_pr_refers_to_the_plan_without_closing_it(tmp_path):
    from issue_runner.orchestrator import RunReport, _pr_body

    store = TicketStore(tmp_path, issue_ref="17")
    store.plan_fingerprint = "abc"

    body = _pr_body(ISSUE, store, RunReport(branch="b"))

    assert body.startswith("Refs #17")
    assert "Closes #17" not in body


def test_a_plan_issue_run_mirrors_progress_into_the_plan(git_repo, cfg):
    from issue_runner import plan_issue

    body = plan_body(("subtract ints", "subtract(5,3) == 2"))
    cfg.plan_issue = plan_issue.parse(body)
    state = {"body": body}
    seen = []

    def edit(new):
        seen.append(new)
        state["body"] = new

    cfg.plan_mirror = plan_issue.PlanBodyMirror("o/r", 17, fetch=lambda: state["body"], edit=edit)
    client = FakeClient(
        [
            (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
            ("done", implement(git_repo)),
            (verdict("pass"), None),
        ]
    )

    run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert any("- [ ] wip subtract ints" in b for b in seen)
    assert "- [x] subtract ints — assert: subtract(5,3) == 2" in state["body"]
    assert "### Phase 1: Maths · `done`" in state["body"]


def gated_plan_body(phases, final):
    """phases: [(name, [(title, assertion)], [gate command])]."""
    parts = ["<!-- plan-gh:plan v1 -->", "## Implementation Phases", ""]
    for number, (name, tasks, gates) in enumerate(phases, start=1):
        parts += [f"### Phase {number}: {name} · `idle`", "", "#### 1. Build", ""]
        parts += [f"- [ ] {title} — assert: {assertion}" for title, assertion in tasks]
        parts += ["", "#### 2. Testing Strategy", ""]
        parts += [f"- [ ] `{command}` — gate" for command in gates]
        parts.append("")
    parts += ["## Validation Commands", ""]
    parts += [f"- [ ] `{command}` — final" for command in final]
    return "\n".join(parts) + "\n"


def one_ticket_script(git_repo):
    return [
        (json.dumps({"test_path": "test_sub.py"}), write_test(git_repo, "assert RED")),
        ("done", implement(git_repo)),
        (verdict("pass"), None),
    ]


def test_a_failing_phase_gate_stops_before_the_next_phase(git_repo, cfg, pull_requests):
    from issue_runner import plan_issue

    cfg.repo = "owner/repo"
    cfg.run_plan_commands = True
    cfg.plan_issue = plan_issue.parse(
        gated_plan_body(
            [
                ("One", [("subtract ints", "subtract(5,3) == 2")], ["false"]),
                ("Two", [("add ints", "add(2,2) == 4")], ["true"]),
            ],
            ["true"],
        )
    )
    client = FakeClient(one_ticket_script(git_repo))  # phase 2's ticket must never start

    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert report.blocked == 1
    assert "phase 1 gate FAILED: false" in report.details
    assert [t.status for t in store.tickets] == ["done", "pending"]
    assert pull_requests.created == []


def test_a_failing_final_gate_opens_no_pull_request(git_repo, cfg, pull_requests):
    from issue_runner import plan_issue

    cfg.repo = "owner/repo"
    cfg.run_plan_commands = True
    cfg.plan_issue = plan_issue.parse(
        gated_plan_body([("One", [("subtract ints", "subtract(5,3) == 2")], ["true"])], ["false"])
    )

    client = FakeClient(one_ticket_script(git_repo))
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert "phase 1 gate passed: true" in report.details
    assert "final gate FAILED: false" in report.details
    assert pull_requests.created == []


def test_a_final_gate_that_moves_the_branch_fails(git_repo, cfg, pull_requests):
    from issue_runner import plan_issue

    cfg.repo = "owner/repo"
    cfg.run_plan_commands = True
    cfg.plan_issue = plan_issue.parse(
        gated_plan_body(
            [("One", [("subtract ints", "subtract(5,3) == 2")], ["true"])],
            ["git commit --allow-empty -m sneaky"],
        )
    )

    client = FakeClient(one_ticket_script(git_repo))
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert any(
        d.startswith("final gate FAILED: git commit --allow-empty -m sneaky") for d in report.details
    )
    assert pull_requests.created == []


def test_plan_gates_do_not_run_without_consent(git_repo, cfg, pull_requests):
    from issue_runner import plan_issue

    cfg.repo = "owner/repo"
    marker = git_repo / "ran"
    body = gated_plan_body(
        [("One", [("subtract ints", "subtract(5,3) == 2")], [f"touch {marker}"])],
        [f"touch {marker}"],
    )
    cfg.plan_issue = plan_issue.parse(body)
    state = {"body": body}
    cfg.plan_mirror = plan_issue.PlanBodyMirror(
        "o/r", 17, fetch=lambda: state["body"], edit=lambda new: state.update(body=new)
    )

    client = FakeClient(one_ticket_script(git_repo))
    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert not marker.exists()
    assert report.blocked == 0 and pull_requests.created
    assert report.details.count(f"plan gate not run (no --run-plan-commands): touch {marker}") == 2
    assert f"- [ ] `touch {marker}` — gate" in state["body"]
    assert "### Phase 1: One · `done`" in state["body"]


def test_gates_already_ticked_in_the_plan_start_as_passed(git_repo, cfg):
    from issue_runner import plan_issue

    body = gated_plan_body([("One", [("subtract ints", "subtract(5,3) == 2")], ["false"])], ["false"])
    cfg.plan_issue = plan_issue.parse(body.replace("- [ ] `false`", "- [x] `false`"))

    run_issue(cfg, FakeClient([]), ISSUE, state_dir=git_repo / ".state", plan_only=True)

    store = TicketStore(git_repo / ".state", issue_ref="17")
    store.load()
    assert [status for _, _, status in store.plan_gates] == ["pass", "pass"]


def test_only_the_earliest_unfinished_plan_phase_may_build(tmp_path):
    from issue_runner import plan_issue
    from issue_runner.orchestrator import _current_plan_phase

    plan = plan_issue.parse(
        gated_plan_body(
            [("One", [("a", "a() == 1")], ["true"]), ("Two", [("b", "b() == 2")], ["true"])], []
        )
    )
    store = TicketStore(tmp_path, issue_ref="17")
    store.set_tickets(plan.tickets)
    store.tickets[0].status = "blocked"

    assert _current_plan_phase(store, store.ready()) == []
    store.tickets[0].status = "done"
    assert [t.title for t in _current_plan_phase(store, store.ready())] == ["b"]


def test_a_failed_gate_still_blocks_a_rerun_without_consent(git_repo, cfg, pull_requests):
    from issue_runner import plan_issue

    cfg.repo = "owner/repo"
    cfg.run_plan_commands = True
    cfg.plan_issue = plan_issue.parse(
        gated_plan_body([("One", [("subtract ints", "subtract(5,3) == 2")], ["false"])], ["true"])
    )
    client = FakeClient(one_ticket_script(git_repo))
    assert run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state").blocked == 1

    cfg.run_plan_commands = False
    report = run_issue(cfg, FakeClient([]), ISSUE, state_dir=git_repo / ".state")

    assert report.blocked >= 1
    assert any("FAILED in an earlier run: false" in d for d in report.details)
    assert pull_requests.created == []


def test_a_gate_that_changes_the_worktree_fails(git_repo, cfg, pull_requests):
    from issue_runner import plan_issue

    cfg.repo = "owner/repo"
    cfg.run_plan_commands = True
    cfg.plan_issue = plan_issue.parse(
        gated_plan_body(
            [("One", [("subtract ints", "subtract(5,3) == 2")], ["touch stray.txt"])], ["true"]
        )
    )
    client = FakeClient(one_ticket_script(git_repo))

    report = run_issue(cfg, client, ISSUE, state_dir=git_repo / ".state")

    assert any(
        "phase 1 gate FAILED: touch stray.txt" in d and "stray.txt" in d.split("—")[-1]
        for d in report.details
    )
    assert pull_requests.created == []


def test_a_timed_out_gate_stops_everything_it_started(git_repo, cfg):
    import time

    from issue_runner.orchestrator import _run_plan_command

    cfg.test_timeout_s = 1
    late = git_repo / "late.txt"

    passed, output = _run_plan_command(cfg, f"(sleep 2; touch {late}) & sleep 30")
    time.sleep(3)

    assert (passed, output) == (False, "timed out after 1s")
    assert not late.exists()
