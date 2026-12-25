"""Error types and error/retry classification shared by the coding-agent backends.

Single home for the exceptions the agent layer raises and for deciding whether
a gateway error is retryable, fatal, or unknown — so this logic is not
duplicated inside the individual backend modules.

Pi and its gateway (antchat/litellm) fail transiently: 429 rate-limit, 5xx,
"overloaded", "too many requests". These clear on their own after a short wait,
so re-invoking is worth it. Auth/permission failures (401/403) are NOT transient
— retrying wastes time and never succeeds — so they surface immediately.
Unknown errors are also not retried, to avoid masking real bugs (agent/import
failures) with retries. Pi itself does no internal 429 retry (verified in
@mariozechner/pi-coding-agent), so without this layer a single rate-limit hit
aborts the whole propose phase.
"""

import asyncio
import logging
import re

from tenacity import retry_if_exception

from antomnievo.model.trajectory import Trajectory
from antomnievo.model.usage_stats import UsageStats

logger = logging.getLogger(__name__)

MAX_RETRY_ATTEMPTS: int = 5

# Substrings (matched case-insensitively) that mark a transient, retryable
# gateway error. Matched against the Pi subprocess stderr (which surfaces in
# the RuntimeError message from invoke_pi_coding_agent) and against
# Trajectory.errors entries parsed from a clean Pi exit.
_RETRYABLE_MARKERS: tuple[str, ...] = (
    "429", "rate limit", "rate_limit", "ratelimit", "too many requests",
    "retry-after", "retry_after", "overloaded", "service unavailable",
    "temporarily unavailable", "try again", "502", "503", "504",
    "bad gateway", "gateway timeout",
    "connection error", "connection reset", "connection refused",
    "connection closed", "connect timeout",
)
# Unlike a bare substring, a status-shaped 500 does not accidentally turn
# unrelated record sizes, timestamps or identifiers into transient errors.
_HTTP_500 = re.compile(
    r"(?<!\d)500\s+(?:internal\s+)?server\s+error\b"
    r"|\b(?:http(?:/\d(?:\.\d+)?)?|status(?:[_ ]code)?|error(?:[_ ]code)?|stderr)\s*[:=]?\s*500\b"
)

# Substrings that mark a non-transient auth/permission failure. Checked first:
# if any is present the error is 'fatal' regardless of concurrent retryable
# markers (e.g. a "401" output bundled with "rate limit" text still stays
# fatal — retrying won't fix the auth problem).
_FATAL_MARKERS: tuple[str, ...] = (
    "401", "403", "unauthorized", "forbidden", "invalid api key",
    "invalid_api_key", "not authorized", "authentication",
)


class AgentTimeoutError(asyncio.TimeoutError):
    """An agent subprocess exceeded its timeout and was killed."""


class AgentOutputBudgetExceededError(RuntimeError):
    """An agent subprocess emitted more output than the configured cap.

    Subclasses RuntimeError so it joins the single exception-based retry path,
    but is explicitly excluded from retries — a runaway output loop is a
    bug, not a transient gateway error, and retrying it would just burn the
    budget again.
    """


class AgentClassifiedError(RuntimeError):
    """A failure with an authoritative classification, independent of its display text."""

    def __init__(
        self, message: str, classification: str, *,
        trajectory: Trajectory | None = None, usage_stats: UsageStats | None = None,
    ):
        super().__init__(message)
        self.classification = classification
        self.trajectory = trajectory
        self.usage_stats = usage_stats


class AgentEmptyResponseError(RuntimeError):
    """An agent model returned repeated empty responses (transient gateway overload).

    Distinct from message-based classification: an empty assistant message
    carries no error text, so nothing matches ``_RETRYABLE_MARKERS`` and the
    failure would slip past ``classify_agent_error`` as 'unknown' — never retried,
    never surfaced in ``trajectory.errors`` (Pi exits 0). Detected by shape via
    ``find_degenerate_ending`` and raised as this type so it joins the same
    retry path as 429s.
    """


def classify_agent_error(text: str) -> str:
    """Classify an agent/gateway error string as ``'retryable'``, ``'fatal'``, or ``'unknown'``.

    ``'retryable'`` — transient (429 / rate-limit / 5xx / overloaded): wait + retry.
    ``'fatal'``     — auth/permission (401/403): surface immediately, do not retry.
    ``'unknown'``   — neither: surface immediately (don't mask real bugs with retries).
    """
    if not text:
        return "unknown"
    low = text.lower()
    if any(m in low for m in _FATAL_MARKERS):
        return "fatal"
    if any(m in low for m in _RETRYABLE_MARKERS) or low.strip() == "500" or _HTTP_500.search(low):
        return "retryable"
    return "unknown"


# Claude result diagnostics and legacy stderr may still contain incidental
# request IDs. Interpret only status-shaped numbers, not arbitrary substrings.
_CLAUDE_STATUS = re.compile(
    r"(?:^\s*|\b(?:http(?:/\d(?:\.\d)?)?|status(?:[_ ]code)?|error(?:[_ ]code)?)\s*[:=]?\s*)"
    r"([45]\d{2})(?!\d)",
    re.IGNORECASE | re.MULTILINE,
)


# Match textual diagnostics as phrases. For example, "separate limits"
# contains "rate limit" but is not evidence of a transient gateway failure.
_CLAUDE_TRANSIENT = re.compile(
    r"\b(?:rate[ _-]?limit(?:s|ed|ing)?|"
    + "|".join(re.escape(m) for m in _RETRYABLE_MARKERS if not m.isdigit() and not m.startswith("rate"))
    + r")(?:_(?:error|exceeded))?\b",
    re.IGNORECASE,
)


def classify_claude_error_text(text: str) -> str:
    statuses = {int(match) for match in _CLAUDE_STATUS.findall(text)}
    if statuses & {401, 403} or any(m in text.lower() for m in _FATAL_MARKERS if not m.isdigit()):
        return "fatal"
    if statuses:
        return "retryable" if all(code == 429 or 500 <= code <= 599 for code in statuses) else "unknown"
    return "retryable" if _CLAUDE_TRANSIENT.search(text) else "unknown"


def is_retryable_agent_error(exc: BaseException) -> bool:
    """True for transient RuntimeErrors (429 / rate-limit / 5xx) and for
    ``AgentEmptyResponseError`` (repeated empty model responses — transient
    gateway overload by shape, no error text to classify). Auth (401/403)
    and unknown errors return False — not retried (retrying auth is pointless,
    retrying unknowns masks bugs)."""
    if isinstance(exc, (AgentOutputBudgetExceededError, AgentTimeoutError)):
        return False
    if isinstance(exc, AgentClassifiedError):
        return exc.classification == "retryable"
    if isinstance(exc, AgentEmptyResponseError):
        return True
    return isinstance(exc, RuntimeError) and classify_agent_error(str(exc)) == "retryable"


# Retry only on transient exceptions. Callers that surface a transient result
# (e.g. a clean Pi exit whose parsed trajectory carries a rate-limit error) should
# raise a RuntimeError so it joins this single retry path — see
# the shared proposer invocation path. Matches the repo's kira_agent
# retry-on-exception idiom.
RETRYABLE = retry_if_exception(is_retryable_agent_error)


def log_retry_sleep(retry_state) -> None:
    """tenacity ``before_sleep`` hook: log one line before each backoff sleep."""
    wait = retry_state.next_action.sleep if retry_state.next_action else 0.0
    outcome = retry_state.outcome
    exc = outcome.exception() if outcome is not None else None
    cause = str(exc)[:200] if exc is not None else "transient error"
    logger.warning(
        f"Coding agent transient error (attempt {retry_state.attempt_number}/"
        f"{MAX_RETRY_ATTEMPTS}), retrying in {wait:.1f}s: {cause}"
    )
