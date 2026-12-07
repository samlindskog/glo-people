"""Provider outages in plain words: what a failure of OpenAI (the agents, the embeddings) or
Firecrawl (enrichment) means for the person and what to do about it, and the last one seen per
service in this process. A classifier over the providers' exceptions; no I/O.

The surfaces answer an outage with its `message` instead of a traceback; the runner pauses a run
on one that will pass once a person acts (credits, a rejected key) so its items wait instead of
failing one after another, and fails an item fast on a missing key; `status()` is what
get_credits shows under `services`.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic_ai import exceptions as ai

from app.integrations import firecrawl

Service = Literal["openai", "firecrawl"]
Kind = Literal["credits", "auth", "not_configured", "rate_limit", "unavailable"]

NEEDS_PERSON: frozenset[str] = frozenset({"credits", "auth", "not_configured"})

MESSAGES: dict[tuple[str, str], str] = {
    ("openai", "credits"):
        "OpenAI answered that the account is out of credits (insufficient_quota). Every agent "
        "step — merging, storing a text, enriching, normalising, answering a question, a "
        "semantic search — fails until credits are added at platform.openai.com → Settings → "
        "Billing. Nothing was written. Tell the person; do not retry. A run paused for this "
        "continues with resume_run once credits are back.",
    ("openai", "auth"):
        "OpenAI rejected the server's API key (HTTP 401/403): OPENAI_API_KEY is wrong or revoked. "
        "A developer must set a new key on the server. Nothing was written; do not retry.",
    ("openai", "not_configured"):
        "No OpenAI API key (OPENAI_API_KEY) is set on the server: the agents cannot run until a "
        "developer sets one. Nothing was written.",
    ("openai", "rate_limit"):
        "OpenAI is rate-limiting this account right now; wait a minute and try once more (a run "
        "goes on by itself).",
    ("openai", "unavailable"):
        "OpenAI is not answering right now; try again in a few minutes.",
    ("firecrawl", "credits"):
        "Firecrawl answered that the account is out of credits (HTTP 402). Enrichment, site "
        "reads and company research stop until credits are added at firecrawl.dev → Billing; "
        "a run paused for this continues with resume_run. Everything else (lookups, searches, "
        "edits, merges without enrichment) works as usual.",
    ("firecrawl", "auth"):
        "Firecrawl rejected the server's API key (HTTP 401/403): FIRECRAWL_API_KEY is wrong or "
        "revoked. A developer must set a new key; enrichment is unavailable until then.",
    ("firecrawl", "not_configured"):
        "No Firecrawl API key (FIRECRAWL_API_KEY) is set on the server: enrichment is unavailable "
        "until a developer sets one.",
    ("firecrawl", "rate_limit"):
        "Firecrawl is rate-limiting this account right now; wait a minute and try once more.",
    ("firecrawl", "unavailable"):
        "Firecrawl is not answering right now; try again in a few minutes.",
}


@dataclass(frozen=True)
class Outage:
    service: Service
    kind: Kind
    detail: str = ""            # the provider's own words, for the log

    @property
    def message(self) -> str:
        return MESSAGES[(self.service, self.kind)]

    @property
    def needs_person(self) -> bool:
        """Only a person can end it (credits, a key); retrying is pointless."""
        return self.kind in NEEDS_PERSON

    @property
    def pauses_run(self) -> bool:
        """A run waits for it: credits or a key that will come back. A missing key is a
        deployment fact, so an item fails fast with the message instead."""
        return self.kind in ("credits", "auth")

    @property
    def reason(self) -> str:
        """The run's pause reason: 'openai credits', 'firecrawl auth'…"""
        return f"{self.service} {self.kind.replace('_', ' ')}"

    def public(self) -> dict[str, Any]:
        return {"service": self.service, "kind": self.kind, "message": self.message,
                "needs_person": self.needs_person}


_QUOTA_WORDS = ("insufficient_quota", "exceeded your current quota", "billing")


def _text(exc: BaseException) -> str:
    parts = [str(exc)]
    for attr in ("body", "code", "type", "provider_error_code", "provider_error_type"):
        v = getattr(exc, attr, None)
        if v:
            parts.append(str(v))
    return " ".join(parts).lower()


def _openai_kind(status: int | None, text: str) -> Kind | None:
    if status == 429:
        return "credits" if any(w in text for w in _QUOTA_WORDS) else "rate_limit"
    if status in (401, 403):
        return "auth"
    if status is not None and status >= 500:
        return "unavailable"
    return None


def classify(exc: BaseException) -> Outage | None:
    """The outage an exception is, or None for an ordinary error (a bad request, a validation
    failure, a tool's own refusal)."""
    text = _text(exc)
    # Firecrawl: its client raises typed errors
    if isinstance(exc, firecrawl.CreditsExhausted):
        return Outage("firecrawl", "credits", str(exc))
    if isinstance(exc, firecrawl.NotConfigured):
        return Outage("firecrawl", "not_configured", str(exc))
    if isinstance(exc, firecrawl.FirecrawlError):
        if "http 401" in text or "http 403" in text:
            return Outage("firecrawl", "auth", str(exc))
        if "http 429" in text:
            return Outage("firecrawl", "rate_limit", str(exc))
        if any(f"http {c}" in text for c in (500, 502, 503, 504)):
            return Outage("firecrawl", "unavailable", str(exc))
        return None
    # OpenAI through pydantic-ai: the categorised classes when the provider mapping set them
    if isinstance(exc, ai.ModelQuotaExceededError):
        return Outage("openai", "credits", str(exc))
    if isinstance(exc, ai.ModelAuthenticationError):
        return Outage("openai", "auth", str(exc))
    if isinstance(exc, ai.ModelRateLimitError):
        return Outage("openai", "credits" if any(w in text for w in _QUOTA_WORDS) else "rate_limit",
                      str(exc))
    if isinstance(exc, (ai.ModelOverloadedError, ai.ModelServerError, ai.ModelUnavailableError,
                        ai.ModelConnectionError, ai.ModelTimeoutError)):
        return Outage("openai", "unavailable", str(exc))
    if isinstance(exc, ai.ModelHTTPError):
        kind = _openai_kind(exc.status_code, text)
        return Outage("openai", kind, str(exc)) if kind else None
    if isinstance(exc, ai.UserError) and "api_key" in text.replace(" ", "_"):
        return Outage("openai", "not_configured", str(exc))
    # the OpenAI SDK itself (the embeddings client)
    mod = type(exc).__module__ or ""
    if mod.startswith("openai"):
        status = getattr(exc, "status_code", None)
        if status is None and type(exc).__name__ in ("APIConnectionError", "APITimeoutError"):
            return Outage("openai", "unavailable", str(exc))
        kind = _openai_kind(status, text)
        return Outage("openai", kind, str(exc)) if kind else None
    return None


# --- the last outage per service -------------------------------------------------------------------

_last: dict[str, dict[str, Any]] = {}


def note(exc: BaseException) -> Outage | None:
    """Classify and remember: the outage, or None when the error is not one."""
    outage = classify(exc)
    if outage is not None:
        _last[outage.service] = {**outage.public(), "detail": outage.detail[:300],
                                 "at": datetime.now(UTC).isoformat(timespec="seconds")}
    return outage


def recovered(service: Service) -> None:
    """A call to the service succeeded: whatever was noted is over."""
    _last.pop(service, None)


def status() -> dict[str, dict[str, Any] | None]:
    """Per service, the last outage seen in this process since it last answered, or None."""
    return {"openai": _last.get("openai"), "firecrawl": _last.get("firecrawl")}


def reset() -> None:
    _last.clear()
