"""Verify phase: a read-only Copilot call judges test robustness and routes the loop."""

from dataclasses import dataclass, field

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
    advisory: list[str] = field(default_factory=list)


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

Send work back only for a BLOCKING finding: a requirement of this sub-task
that the change or its test gets wrong, leaves out or does not test. Every
blocking finding must quote the requirement it breaks, either the exact words
from the sub-task's title, description or required assertion above, or one of
these standing rules:
- S1: the change must not break or weaken existing tests;
- S2: the test must exercise the real behaviour, not a stub or tautology;
- S3: the change stays in the files this sub-task names unless it needs another.
Everything else you notice is ADVISORY: list it, but it never sends work back.
That includes a stronger test you can imagine, an edge case the sub-task does not
ask for, and style, naming or wording. Never send work back for:
- how many expect calls check one behaviour (a guard plus one expectation, or
  one parameterised table, is one logical assertion);
- behaviour that belongs to another sub-task.
A minimal edit to another existing test is acceptable when this sub-task
deliberately changes the behaviour that test pins.

Choose exactly one verdict:
- "refine_test"  -> a blocking finding in the test (explain in test_feedback)
- "rework_code"  -> a blocking finding in the implementation; the test is fine (explain in code_feedback)
- "pass"         -> no blocking finding

{rules}
Reply with ONLY this JSON (no prose):
{{
  "verdict": "pass" | "refine_test" | "rework_code",
  "reasons": ["<short reasons>"],
  "blocking": [{{"requirement": "<exact quote from the sub-task, or S1, S2 or S3>", "problem": "<what is wrong>"}}],
  "advisory": ["<observations that do not send work back>"],
  "test_feedback": "<what the tester must improve, if refine_test>",
  "code_feedback": "<what the coder must fix, if rework_code>"
}}
{feedback}"""


STANDING_RULES = ("S1", "S2", "S3")
MIN_QUOTE = 12  # characters: shorter quotes match too much of any ticket to mean anything
UNQUOTED = (
    "a send-back needs at least one blocking finding whose requirement quotes the "
    "sub-task's exact words or names S1, S2 or S3. If no requirement is broken, return "
    '"pass" and list the point under advisory.'
)


def _normalise(text: str) -> str:
    return " ".join(text.lower().replace("`", "").replace('"', "").replace("'", "").split())


def _split_blocking(ticket: Ticket, raw) -> tuple[list[str], list[str]]:
    """Blocking findings that quote the ticket or a standing rule, and the rest as advice."""
    source = _normalise(f"{ticket.title} {ticket.description} {ticket.test_assertion}")
    blocking, unquoted = [], []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        requirement = str(item.get("requirement", "")).strip()
        problem = str(item.get("problem", "")).strip()
        quote = _normalise(requirement).strip(" .,;:")
        cited = requirement.split(":")[0].strip().upper() in STANDING_RULES or (
            len(quote) >= MIN_QUOTE and quote in source
        )
        (blocking if cited else unquoted).append(f"{requirement}: {problem}".strip(": "))
    return blocking, unquoted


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
    for attempt in range(2):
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
            advisory = [str(a) for a in data.get("advisory") or [] if str(a).strip()]
            blocking, unquoted = _split_blocking(ticket, data.get("blocking"))
            advisory += unquoted
            if verdict != "pass" and not blocking:
                if attempt == 0:
                    raise VerifyError(UNQUOTED)
                # asked twice: a send-back that cites no requirement is advice, not a defect
                verdict = "pass"
                advisory += [str(r) for r in data.get("reasons", [])]
                data = dict(data, test_feedback="", code_feedback="")
            return Verdict(
                verdict=verdict,
                reasons=list(data.get("reasons", [])),
                test_feedback=str(data.get("test_feedback", "")),
                code_feedback=str(data.get("code_feedback", "")),
                advisory=advisory,
            )
        except (JsonExtractError, VerifyError, TypeError) as e:
            last_error = str(e)
            extra = f"\nYOUR PREVIOUS REPLY WAS INVALID (fix this):\n{last_error}"
    raise VerifyError(f"verifier failed: {last_error}")
