"""Shared plumbing for every pydantic-ai agent in the app: the model to run on (or its fake),
usage limits, the dependencies web-reading tools receive, a budgeted page-fetch helper, and the
property catalog rendered for prompts."""

import contextvars
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import RetryPromptPart, ToolCallPart
from pydantic_ai.usage import UsageLimits

from app import outages
from app.config import get_settings
from app.integrations.firecrawl import AsyncFirecrawl, BudgetExceeded, FirecrawlError
from app.properties import Property

REQUEST_LIMIT = 6
MAX_PROMPT_CHARS = 8000       # page text handed to an agent


@dataclass
class AgentDeps:
    """What web-reading agent tools can reach: a budgeted Firecrawl client and a scratch space
    for per-run counters. Callers that need more (workflows) subclass it."""

    firecrawl: AsyncFirecrawl | None = None
    notes: dict[str, Any] = field(default_factory=dict)

    async def aclose(self) -> None:
        if self.firecrawl is not None:
            await self.firecrawl.aclose()


_model_cache: tuple[tuple[Any, ...], Any] | None = None


def configured_model() -> Any:
    """The model every agent runs on, built once per process: for an `openai:` name an
    OpenAIResponsesModel over a client with this app's request deadline and retry count
    (`model_timeout_s`, `model_max_retries`; the SDK's own defaults are 600 s and two retries,
    which held a run on one hung request); any other name is handed to pydantic-ai as it is."""
    global _model_cache
    s = get_settings()
    key = (s.agent_model, s.model_timeout_s, s.model_max_retries,
           s.openai_api_key or os.environ.get("OPENAI_API_KEY", ""))
    if _model_cache is None or _model_cache[0] != key:
        _model_cache = (key, _build_model(*key))
    return _model_cache[1]


def _build_model(name: str, timeout_s: float, retries: int, api_key: str) -> Any:
    if not name.startswith("openai:") or not api_key:
        return name          # pydantic-ai's own client; without a key (CI, fakes) as before
    import httpx
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIResponsesModel
    from pydantic_ai.providers.openai import OpenAIProvider
    client = AsyncOpenAI(api_key=api_key, max_retries=retries,
                         timeout=httpx.Timeout(timeout_s, connect=15.0))
    return OpenAIResponsesModel(name.split(":", 1)[1], provider=OpenAIProvider(openai_client=client))


def model_settings() -> dict[str, Any]:
    model = get_settings().agent_model
    if model.startswith("openai"):
        return {"openai_reasoning_effort": "low"}
    return {}


Emit = Callable[..., None]            # emit(kind, message, **data)


# Model usage of the current assistant item, summed over every agent call made while it runs
# (the runner sets a fresh dict per item and keeps the total on the item's result).
USAGE: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar("agent_usage", default=None)


def _count(usage: Any) -> None:
    acc = USAGE.get()
    if acc is None or usage is None:
        return
    acc["input"] = acc.get("input", 0) + int(getattr(usage, "input_tokens", 0) or 0)
    acc["output"] = acc.get("output", 0) + int(getattr(usage, "output_tokens", 0) or 0)
    acc["requests"] = acc.get("requests", 0) + int(getattr(usage, "requests", 0) or 0)


async def run_agent(agent: Agent, prompt: str, deps: Any = None,
                    request_limit: int = REQUEST_LIMIT, on_event: Emit | None = None) -> Any:
    """Run an agent with the configured model (or its deterministic fake under FAKE_AGENTS) and
    this app's usage limits; returns `.output`. With `on_event`, the run is iterated node by
    node and its tool calls, rejected answers and completion are reported as `agent` events
    (the non-streaming path, so FunctionModel fakes work unchanged). A provider failure (out of
    credits, a rejected key, an outage) is noted in `app.outages` on its way up; a completed
    run clears the note."""
    try:
        output = await _run_agent(agent, prompt, deps, request_limit, on_event)
    except Exception as e:
        outages.note(e)
        raise
    outages.recovered("openai")
    return output


async def _run_agent(agent: Agent, prompt: str, deps: Any, request_limit: int,
                     on_event: Emit | None) -> Any:
    if get_settings().fake_agents:
        from app.agents import fakes
        model: Any = fakes.model_for(agent)
    else:
        model = configured_model()
    kwargs: dict[str, Any] = {"deps": deps, "model": model,
                              "usage_limits": UsageLimits(request_limit=request_limit),
                              "model_settings": model_settings()}
    if on_event is None:
        result = await agent.run(prompt, **kwargs)
        _count(result.usage() if callable(result.usage) else result.usage)
        return result.output
    short = (agent.name or "agent").rsplit(".", 1)[-1]
    on_event("agent", f"{short}: thinking", agent=short)
    async with agent.iter(prompt, **kwargs) as run:
        async for node in run:
            if Agent.is_call_tools_node(node):
                for part in node.model_response.parts:
                    if isinstance(part, ToolCallPart) and not part.tool_name.startswith("final_result"):
                        on_event("agent", f"{short}: calling {part.tool_name}", agent=short,
                                 tool=part.tool_name, args=str(part.args)[:200])
            elif Agent.is_model_request_node(node):
                for part in node.request.parts:
                    if isinstance(part, RetryPromptPart):
                        on_event("agent", f"{short}: answer rejected, retrying", agent=short,
                                 reason=str(part.content)[:300])
    result = run.result
    assert result is not None
    usage = run.usage() if callable(run.usage) else run.usage
    _count(usage)
    on_event("agent", f"{short}: done after {usage.requests} request(s)", agent=short,
             requests=usage.requests)
    return result.output


def catalog_prompt(props: Sequence[Property], max_values: int = 12) -> str:
    """The property catalog as an agent reads it: one line per property with type, whether it is
    embeddable (searchable by passage), the canonical values of enum types and, when the caller
    passed coverage, how many people have a value."""
    lines = []
    for p in props:
        bits = [p.type]
        if p.embeddable:
            bits.append("embeddable")
        if p.values:
            more = ", …" if len(p.values) > max_values else ""
            bits.append("values: " + ", ".join(p.values[:max_values]) + more)
        if p.count:
            bits.append(f"{p.count} people")
        desc = f" — {p.description}" if p.description else ""
        lines.append(f"- {p.key} ({'; '.join(bits)}): {p.label}{desc}")
    return "\n".join(lines)


def excerpt(text: str, limit: int = MAX_PROMPT_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "\n…[truncated]"


async def budgeted_fetch(ctx: RunContext[AgentDeps], url: str, counter: str, cap: int,
                         allowed=None) -> str:
    """Fetch a page for an agent tool, bounded by a per-agent counter and the item budget.
    Returns page text or a short explanation the model can act on; never raises."""
    deps = ctx.deps
    n = deps.notes.get(counter, 0)
    if n >= cap:
        return f"Fetch limit reached ({cap}); answer with the information you already have."
    if allowed is not None and not allowed(url):
        return "That URL is outside the allowed site; answer with what you have."
    deps.notes[counter] = n + 1
    try:
        page = await deps.firecrawl.scrape(url, formats=("markdown", "links"))
    except BudgetExceeded as e:
        return f"Budget exhausted ({e}); answer with the information you already have."
    except FirecrawlError as e:
        return f"Could not fetch {url}: {e}"
    if page.status_code and page.status_code >= 400:
        return f"{url} answered HTTP {page.status_code}."
    links = "\n".join(page.links[:60])
    return f"# {page.title}\n\n{excerpt(page.markdown)}\n\n## Links on the page\n{links}"
