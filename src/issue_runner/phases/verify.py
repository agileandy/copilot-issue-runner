"""Verify phase: a read-only Copilot call judges test robustness and routes the loop."""

from dataclasses import dataclass

from ..agent_rules import workspace_rules
from ..config import RunnerConfig
from ..journal import Journal
from ..jsonx import JsonExtractError, extract_json_object
from ..tickets import Ticket

VERDICTS = ("pass", "refine_test", "rework_code")


class VerifyError(RuntimeError):
    pass


@dataclass
class Verdict:
    verdict: str
    reasons: list[str]
    test_feedback: str = ""
    code_feedback: str = ""


ACCESS_SHELL = """\
You have read-only access, but you MAY run the test suite via shell commands.
Read-only git (`git status`, `git diff`, `git log`, `git show`) is allowed; git
commands that change the repository are denied."""
ACCESS_READ_ONLY = """\
You have no shell: you cannot run tests or commands. Judge from the change shown
below, the harness's test result and the files you read with your view and
search tools."""
TRUST_SHELL = """Trust that result. Run tests yourself only if the code or that output looks
   wrong; the harness runs the regression checks after you pass the ticket."""
TRUST_READ_ONLY = """Trust that result. The harness runs the regression checks after you pass
   the ticket."""

VERIFY_PROMPT = """\
You are the verifier in an automated TDD pipeline working on this repository.
{access}

Sub-task under review: {title}
Description: {description}
Required single logical assertion: {test_assertion}
The test lives at: {test_path}
The implementation is the uncommitted change in the current working tree:
{changes}

{history}

Judge, in this order:
1. Is the test ROBUST? It must genuinely exercise the asserted behaviour,
   cover the relevant edge cases for this ticket, use exactly one logical
   assertion, and not be a stub or tautology.
2. Does the implementation pass the test? The harness ran `{test_cmd}` just
   before this review:
{harness_result}
   {trust}

Judge only what this repository and its tests can prove. Proof on a deployed,
Dev, live or running stack is a post-merge step the orchestrator owns, and no
build round can produce it. Never return "refine_test" or "rework_code" for
missing live, Dev, deployed or running-stack evidence, even when the ticket
text or a repository instruction file (such as AGENTS.md) asks for it. Every
other repository rule still applies.

Send work back only for a real gap in THIS sub-task's behaviour or its test.
Never send it back for:
- how many expect calls check one behaviour (a guard plus one expectation, or
  one parameterised table, is one logical assertion);
- behaviour that belongs to another sub-task;
- style, naming or wording.
A minimal edit to another existing test is acceptable when this sub-task
deliberately changes the behaviour that test pins.

Choose exactly one verdict:
- "refine_test"  -> the test is weak, a stub, or misses edge cases (explain in test_feedback)
- "rework_code"  -> the test is robust but the implementation is wrong or fails (explain in code_feedback)
- "pass"         -> the test is robust AND the implementation passes it

{rules}
Reply with ONLY this JSON (no prose):
{{
  "verdict": "pass" | "refine_test" | "rework_code",
  "reasons": ["<short reasons>"],
  "test_feedback": "<what the tester must improve, if refine_test>",
  "code_feedback": "<what the coder must fix, if rework_code>"
}}
{feedback}"""


def verify_step(
    client,
    cfg: RunnerConfig,
    ticket: Ticket,
    test_path: str,
    journal: Journal | None = None,
    harness_result: str = "   (not available)",
    changes: str = "`git status` and `git diff HEAD` show it.",
) -> Verdict:
    journal = journal or Journal()
    if cfg.verifier_shell:
        thread = journal.thread(ticket)
        history = (
            "Earlier rounds of this sub-task, if any, are recorded on its own issue:\n"
            f"  {thread or '(no issue thread for this run)'}\n"
            "Read that thread before judging, so you do not repeat feedback that has already\n"
            "been given or re-reject something you previously accepted."
        )
    else:
        transcript = journal.transcript(ticket)
        history = (
            "Earlier rounds of this sub-task, oldest first. Do not repeat feedback that has\n"
            "already been given or re-reject something you previously accepted:\n"
            + transcript
            if transcript
            else "This is the first review of this sub-task."
        )
    extra = ""
    last_error = "no attempt"
    for _ in range(2):
        prompt = VERIFY_PROMPT.format(
            title=ticket.title,
            description=ticket.description,
            test_assertion=ticket.test_assertion,
            test_path=test_path,
            test_cmd=cfg.test_cmd.format(test_path=test_path),
            harness_result=harness_result,
            changes=changes,
            history=history,
            access=ACCESS_SHELL if cfg.verifier_shell else ACCESS_READ_ONLY,
            trust=TRUST_SHELL if cfg.verifier_shell else TRUST_READ_ONLY,
            rules=workspace_rules(cfg, test_path, can_run=cfg.verifier_shell),
            feedback=extra,
        )
        reply = client.run(
            prompt, role="verifier", read_only=True, session_name=f"verifier-t{ticket.id}"
        )
        try:
            data = extract_json_object(reply)
            verdict = data.get("verdict")
            if verdict not in VERDICTS:
                raise VerifyError(f"invalid verdict {verdict!r}; must be one of {VERDICTS}")
            return Verdict(
                verdict=verdict,
                reasons=list(data.get("reasons", [])),
                test_feedback=str(data.get("test_feedback", "")),
                code_feedback=str(data.get("code_feedback", "")),
            )
        except (JsonExtractError, VerifyError, TypeError) as e:
            last_error = str(e)
            extra = f"\nYOUR PREVIOUS REPLY WAS INVALID (fix this):\n{last_error}"
    raise VerifyError(f"verifier failed: {last_error}")
