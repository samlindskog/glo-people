"""A provider outage — OpenAI out of credits or rejecting the key, Firecrawl out of credits — is
answered in plain words with what to do, a run hit by it pauses instead of failing its items one
by one, and get_credits shows the last such failure per service."""

import httpx
import openai
import pytest
from pydantic_ai import exceptions as ai

from app import embedder, outages
from app.agents import common as agent_common
from app.assistants import runner
from app.config import get_settings
from app.integrations import firecrawl
from app.mongo import db
from tests.conftest import import_people
from tests.test_mcp import call, init

CSV = """Name,Email,Bio
Ada Okafor,ada@x.io,payments
Bo Chen,bo@x.io,farming
"""


def _openai_error(cls, status, code, message):
    req = httpx.Request("POST", "https://api.openai.com/v1/responses")
    body = {"message": message, "type": code, "code": code}
    return cls(message, response=httpx.Response(status, request=req, json={"error": body}),
               body=body)


QUOTA = _openai_error(openai.RateLimitError, 429, "insufficient_quota",
                      "You exceeded your current quota, please check your plan and billing details.")
BAD_KEY = _openai_error(openai.AuthenticationError, 401, "invalid_api_key",
                        "Incorrect API key provided")


@pytest.fixture(autouse=True)
def _fakes(monkeypatch):
    embedder.set_embedder(embedder.FakeEmbedder(512))
    monkeypatch.setattr(get_settings(), "fake_agents", True)
    outages.reset()
    yield
    outages.reset()


def test_classify_names_the_outage_and_its_remedy():
    quota = outages.classify(QUOTA)
    assert quota and (quota.service, quota.kind) == ("openai", "credits") and quota.needs_person
    assert "platform.openai.com" in quota.message and quota.reason == "openai credits"
    auth = outages.classify(BAD_KEY)
    assert auth and auth.kind == "auth" and "OPENAI_API_KEY" in auth.message
    plain = outages.classify(_openai_error(openai.RateLimitError, 429, "rate_limit_exceeded",
                                           "Rate limit reached for gpt-5"))
    assert plain and plain.kind == "rate_limit" and not plain.needs_person
    down = outages.classify(_openai_error(openai.InternalServerError, 503, "server_error", "down"))
    assert down and down.kind == "unavailable"
    # through pydantic-ai, categorised or not
    assert outages.classify(ai.ModelHTTPError(429, "gpt-5", body={"error": {
        "type": "insufficient_quota", "message": "You exceeded your current quota"}})).kind == "credits"
    assert outages.classify(ai.ModelHTTPError(401, "gpt-5", body="bad key")).kind == "auth"
    assert outages.classify(ai.ModelHTTPError(400, "gpt-5", body="bad request")) is None
    # Firecrawl
    fc = outages.classify(firecrawl.CreditsExhausted("Firecrawl: insufficient credits"))
    assert fc and (fc.service, fc.kind) == ("firecrawl", "credits") and "firecrawl.dev" in fc.message
    assert outages.classify(firecrawl.NotConfigured("no key")).kind == "not_configured"
    assert outages.classify(firecrawl.FirecrawlError("Firecrawl HTTP 401: nope")).kind == "auth"
    assert outages.classify(firecrawl.FirecrawlError("Firecrawl HTTP 500: boom")).kind == "unavailable"
    assert outages.classify(firecrawl.NotFound("gone")) is None
    # ordinary errors are not outages
    assert outages.classify(ValueError("unknown property 'x'")) is None
    assert outages.classify(ai.UsageLimitExceeded("too many requests")) is None


def test_the_last_outage_per_service_is_kept_until_the_service_answers():
    assert outages.status() == {"openai": None, "firecrawl": None}
    outages.note(ValueError("nothing"))
    assert outages.status()["openai"] is None
    outages.note(QUOTA)
    seen = outages.status()["openai"]
    assert seen["kind"] == "credits" and seen["needs_person"] and seen["at"] and "quota" in seen["detail"]
    outages.recovered("openai")
    assert outages.status()["openai"] is None


async def _failing_agent(exc):
    async def run(*a, **k):
        raise exc
    return run


async def test_mcp_tools_answer_an_outage_in_plain_words(writer, client_factory, monkeypatch):
    await import_people(writer, CSV, "p.csv", "member")
    ada = str((await db().people.find_one({"name.v": "Ada Okafor"}))["_id"])
    key = (await writer.post("/api/api-keys", json={"name": "w"})).json()["key"]
    c = await client_factory()
    await init(c, key)

    monkeypatch.setattr(agent_common, "_run_agent", await _failing_agent(QUOTA))
    err, msg = await call(c, key, "store_about_person", {"id": ada, "passage": "notes: met at demo day"})
    assert err and "out of credits" in str(msg) and "platform.openai.com" in str(msg)
    assert "Traceback" not in str(msg) and "RateLimitError" not in str(msg)
    err, msg = await call(c, key, "ask_people", {"question": "who builds payments?"})
    assert err and "out of credits" in str(msg)
    err, res = await call(c, key, "get_credits", {})
    assert not err and res["services"]["openai"]["kind"] == "credits"
    assert res["services"]["openai"]["needs_person"] and res["services"]["firecrawl"] is None
    # the semantic search embeds the query with the same account
    class Broken(embedder.FakeEmbedder):
        async def embed(self, texts):
            raise BAD_KEY
    embedder.set_embedder(Broken(512))
    err, msg = await call(c, key, "search_people", {"semantic": {"query": "payments", "fields": ["bio"]}})
    assert err and "rejected the server's API key" in str(msg)
    assert (await call(c, key, "get_credits", {}))[1]["services"]["openai"]["kind"] == "auth"
    # a literal search needs no provider and still works
    err, res = await call(c, key, "search_people", {"filters": [{"field": "name", "op": "contains", "value": "ada"}]})
    assert not err and res["total"] == 1

    # the services answer again: the note is cleared by the next call that goes through
    embedder.set_embedder(embedder.FakeEmbedder(512))
    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "fake_agents", True)
    err, res = await call(c, key, "store_about_person", {"id": ada, "passage": "notes: met at demo day"})
    assert not err, res
    assert (await call(c, key, "get_credits", {}))[1]["services"]["openai"] is None


async def test_a_run_pauses_on_an_outage_and_resumes_when_it_is_over(writer, client_factory,
                                                                     monkeypatch):
    await import_people(writer, CSV, "p.csv", "member")
    key = (await writer.post("/api/api-keys", json={"name": "w"})).json()["key"]
    c = await client_factory()
    await init(c, key)
    monkeypatch.setattr(agent_common, "_run_agent", await _failing_agent(QUOTA))

    # one record now: the storage agent (long prose) hits the outage; the answer says so
    err, res = await call(c, key, "merge_person", {
        "record": {"name": "Ada Okafor", "email": "ada@x.io",
                   "notes": "A long note about Ada that only the storage agent files. " * 3},
        "options": {"review": False}})
    assert not err, res
    assert res["status"] == "paused" and res["pause_reason"] == "openai credits"
    assert "out of credits" in res["error"]
    run = await runner.get_run(res["run_id"])
    assert run["status"] == "paused" and run["pause_reason"] == "openai credits"
    items = await runner.get_items(res["run_id"])
    assert items[0]["status"] == "queued"            # waiting, not failed
    assert await db().people.count_documents({"notes": {"$exists": True}}) == 0

    # credits are back: resume finishes the item
    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "fake_agents", True)
    err, res = await call(c, key, "resume_run", {"run_id": run["id"]})
    assert not err, res
    run = await runner.wait(run["id"])
    assert run["status"] == "done"
    items = await runner.get_items(run["id"])
    assert items[0]["status"] == "done" and "notes" in items[0]["result"].get("written", []) + \
        [c["key"] for c in items[0]["result"].get("changes", [])]
