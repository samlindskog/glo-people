"""The property catalog: specs + registry, creation through `ensure` only, name vectors."""

import pytest
from sqlalchemy import select

from app import db, embedder, people, properties
from app.mongo import db as mongo_db
from app.property_specs import SPECS, STAGES
from tests.conftest import import_people

CSV = """ID,Name,Bio,MRR,Stage,Brand New Column
1,Ada,payments infrastructure for merchants,"$12,000",seed,alpha
2,Bo,climate investor,,Series A,
"""


@pytest.fixture(autouse=True)
def _fake_embedder():
    embedder.set_embedder(embedder.FakeEmbedder(512))


async def _import(client, text=CSV, name="p.csv"):
    return await import_people(client, text, name, "member")


async def _name_rows() -> dict[str, str]:
    pe = db.property_embeddings
    async with db.engine().connect() as conn:
        return {r.key: r.text for r in await conn.execute(select(pe.c.key, pe.c.text))}


async def test_catalog_merges_specs_registry_and_coverage(writer, reader):
    res = await _import(writer)
    assert res["new_properties"] == ["brand_new_column"]    # typed keys already exist
    cat = {p["key"]: p for p in (await reader.get("/api/properties")).json()}
    new = cat["brand_new_column"]
    assert (new["type"], new["embeddable"], new["normalisable"], new["source"], new["count"]) == (
        "text", True, False, "import", 1)
    assert cat["mrr"]["type"] == "number" and not cat["mrr"]["embeddable"]
    assert cat["mrr"]["normalisable"] and cat["mrr"]["source"] == "spec"
    assert cat["stage"]["values"] == list(STAGES) and cat["stage"]["count"] == 2
    assert cat["name"]["type"] == "keyword" and cat["name"]["count"] == 2
    assert cat["bio"]["label"] == "Bio" and cat["col_source"]["label"] == "Source"
    assert "id" not in cat and all(k in cat for k in SPECS)
    doc = await mongo_db().fields.find_one({"_id": "brand_new_column"})
    assert doc["source"] == "import" and "type" not in doc and "embed" not in doc


async def test_ensure_is_the_only_creator(writer):
    assert await properties.ensure(["favourite_tool"], "agent",
                                   descriptions={"favourite_tool": "The tool they like best"}) == [
        "favourite_tool"]
    assert await properties.ensure(["favourite_tool"], "agent") == []       # idempotent
    prop = await properties.get("favourite_tool")
    assert prop.type == "text" and prop.embeddable and prop.source == "agent"
    assert prop.description == "The tool they like best"
    assert (await _name_rows())["favourite_tool"] == "favourite tool: The tool they like best"
    assert (await properties.get("mrr")).description.startswith("Monthly recurring revenue")
    with pytest.raises(properties.PropertyError):
        await properties.ensure(["Bad Key"], "agent")
    with pytest.raises(properties.PropertyError):
        await properties.ensure(["history"], "agent")
    assert not await properties.is_known("history")


async def test_people_writes_accept_known_properties_only(writer):
    r = await writer.post("/api/people", json={"tier": "member",
                                               "fields": {"name": "Zed", "gadget": "lathe"}})
    assert r.status_code == 422 and "unknown property 'gadget'" in r.text
    r = await writer.post("/api/people", json={"tier": "member",
                                               "fields": {"name": "Zed", "phone": "+1 555"}})
    assert r.status_code == 422 and "did you mean 'phone_number'" in r.text
    assert (await properties.suggestions("linkedin_url"))[0] == "linkedin"
    assert (await properties.suggestions("compny"))[0] == "company"
    assert await properties.suggestions("zzzz") == []
    r = await writer.post("/api/search", json={"filters": [{"field": "phone", "op": "exists"}]})
    assert r.status_code == 422 and "in filters; did you mean 'phone_number'" in r.text
    r = await writer.post("/api/people", json={"tier": "member", "fields": {"name": "Zed"}})
    assert r.status_code == 201
    pid = r.json()["id"]
    r = await writer.patch(f"/api/people/{pid}", json={"fields": {"gadget": "lathe"}})
    assert r.status_code == 422
    await properties.ensure(["gadget"], "agent")
    r = await writer.patch(f"/api/people/{pid}", json={"fields": {"gadget": "lathe"}})
    assert r.status_code == 200 and r.json()["gadget"] == "lathe"


async def test_enum_values_are_stored_and_extensible():
    assert await properties.enum_values("model") == ["B2B", "B2C", "Marketplace"]
    assert await properties.add_enum_value("model", "B2B2C", aliases=["b2b2c"], src="agent:x")
    assert not await properties.add_enum_value("model", "B2B2C")               # already there
    assert await properties.enum_values("model") == ["B2B", "B2C", "Marketplace", "B2B2C"]
    doc = await mongo_db().fields.find_one({"_id": "model"})
    extra = doc["enum"]["values"][-1]
    assert extra["v"] == "B2B2C" and extra["aliases"] == ["b2b2c"] and extra["src"] == "agent:x"
    assert len(doc["enum"]["values"]) == 4
    await properties.sync_specs()                                               # idempotent
    doc = await mongo_db().fields.find_one({"_id": "model"})
    assert [e["v"] for e in doc["enum"]["values"]] == ["B2B", "B2C", "Marketplace", "B2B2C"]
    assert await mongo_db().fields.count_documents({}) == len(SPECS)
    with pytest.raises(properties.PropertyError):
        await properties.add_enum_value("bio", "x")
    with pytest.raises(properties.PropertyError):
        await properties.add_enum_value("model", "  ")


async def test_add_alias_records_a_merge():
    assert await properties.add_alias("model", "B2B", "business to business")
    assert not await properties.add_alias("model", "B2B", "business to business")   # known
    assert not await properties.add_alias("model", "B2B", "b2b")                    # the value itself
    lookup = await properties.enum_lookup("model")
    assert lookup["business to business"] == "B2B"
    doc = await mongo_db().fields.find_one({"_id": "model"})
    assert next(e for e in doc["enum"]["values"] if e["v"] == "B2B")["aliases"] == ["business to business"]
    with pytest.raises(properties.PropertyError):
        await properties.add_alias("model", "Nonexistent", "x")


async def test_sync_names_follows_text_changes_and_removals():
    rows = await _name_rows()
    assert rows["model"] == "model: Business model. Values: B2B; B2C; Marketplace"
    assert rows["linkedin"] == "linkedin" and rows["col_source"] == "source"
    assert await properties.sync_names() == 0                                   # up to date
    await properties.add_enum_value("model", "B2B2C")
    assert await properties.sync_names() == 1
    assert (await _name_rows())["model"].endswith("B2B2C")
    await properties.ensure(["gadget"], "agent")
    assert "gadget" in await _name_rows()
    await mongo_db().fields.delete_one({"_id": "gadget"})                      # gone from the data
    properties.reset()
    await properties.sync_names()
    assert "gadget" not in await _name_rows()


async def test_nearest_property_names():
    await properties.ensure(["favourite_tool"], "agent")
    vectors = await embedder.embed_texts(["linkedin", "favourite tool"])
    hits = await properties.nearest(vectors, k=2)
    assert hits[0][0][0] == "linkedin" and hits[0][0][1] == pytest.approx(1.0)
    assert hits[1][0][0] == "favourite_tool"
    assert len(hits[0]) == 2 and hits[0][0][1] >= hits[0][1][1]


async def test_coverage_is_shared_when_a_caller_allows_age(writer, monkeypatch):
    """The storage agent and the planner read the counts dozens of times a minute during a
    run; they take the last scan when it is fresh enough, while the default stays exact."""
    await import_people(writer, "Name,Bio\nAda Okafor,payments\n", "p.csv", "member")
    assert (await people.coverage())["name"]["count"] == 1
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 1
    scans = []
    real = people._coverage

    async def counting():
        scans.append(1)
        return await real()
    monkeypatch.setattr(people, "_coverage", counting)
    await import_people(writer, "Name,Bio\nBo Chen,farming\n", "q.csv", "member")
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 1 and scans == []   # the last scan
    assert (await people.coverage())["name"]["count"] == 2 and scans == [1]              # exact
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 2 and scans == [1]  # refreshed by it
    monkeypatch.setattr(people, "_coverage_cache", None)
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 2 and scans == [1, 1]


async def test_stale_coverage_is_answered_at_once_and_refreshed_behind(writer, monkeypatch):
    """A catalog caller never waits for the scan after the first one: an outdated cache is
    returned and one background scan replaces it."""
    import asyncio

    await import_people(writer, "Name,Bio\nAda Okafor,payments\n", "p.csv", "member")
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 1
    await import_people(writer, "Name,Bio\nBo Chen,farming\n", "q.csv", "member")
    started = asyncio.Event()
    release = asyncio.Event()
    real = people._coverage

    async def slow():
        started.set()
        await release.wait()
        return await real()
    monkeypatch.setattr(people, "_coverage", slow)
    monkeypatch.setattr(people, "_coverage_cache", (people._coverage_cache[0] - 120, people._coverage_cache[1]))
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 1       # stale, at once
    await asyncio.wait_for(started.wait(), 1)
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 1       # one scan in flight
    release.set()
    await asyncio.wait_for(people.coverage_settled(), 5)
    assert (await people.coverage(max_age_s=60))["name"]["count"] == 2


async def test_coverage_counts_current_values_only(writer, reader):
    r = await writer.post("/api/people", json={"tier": "member",
                                               "fields": {"name": "Yan", "bio": "long enough bio"}})
    pid = r.json()["id"]
    count = lambda cat, k: next(p["count"] for p in cat if p["key"] == k)
    assert count((await reader.get("/api/properties")).json(), "bio") == 1
    await writer.patch(f"/api/people/{pid}", json={"fields": {"bio": None}})
    # the write outdated the cached counts: the next read answers them once more and starts
    # the scan that replaces them
    assert count((await reader.get("/api/properties")).json(), "bio") == 1
    await people.coverage_settled()
    assert count((await reader.get("/api/properties")).json(), "bio") == 0
    assert await people.value_counts("name") == [("Yan", 1)]


async def test_drop_property_removes_field_vectors_and_registry_entry(writer, reader, capsys):
    from app import cli
    from app.history import Change  # noqa: F401  (import check: levels unaffected)

    await _import(writer)
    assert (await reader.get("/api/properties")).json() and "brand_new_column" in await _name_rows()
    fe = db.field_embeddings
    async with db.engine().connect() as conn:
        before = (await conn.execute(select(fe.c.field).where(fe.c.field == "brand_new_column"))).all()
    assert before, "the free-text column is embedded"
    # a dry run only lists
    await cli.drop_property(["brand_new_column"], yes=False)
    assert "on 1 document(s)" in capsys.readouterr().out
    assert await mongo_db().people.count_documents({"brand_new_column": {"$exists": True}}) == 1
    await cli.drop_property(["brand_new_column"], yes=True)
    out = capsys.readouterr().out
    assert "removed from 1 document(s); registry entry deleted" in out
    assert await mongo_db().people.count_documents({"brand_new_column": {"$exists": True}}) == 0
    ada = await mongo_db().people.find_one({"name.v": "Ada"})
    assert "brand_new_column" not in ada and ada["rev"] == 2            # a revision bump, no tombstone
    assert "brand_new_column" not in {p["key"] for p in (await reader.get("/api/properties")).json()}
    assert "brand_new_column" not in await _name_rows()
    async with db.engine().connect() as conn:
        assert (await conn.execute(select(fe.c.field).where(fe.c.field == "brand_new_column"))).all() == []
    acts = (await writer.get("/api/activity?action=property.drop")).json()["items"]
    assert acts[0]["target"] == "brand_new_column" and acts[0]["meta"] == {"documents": 1}
    # spec-defined properties are refused; an unknown key is harmless
    with pytest.raises(SystemExit):
        await cli.drop_property(["mrr"], yes=True)
    with pytest.raises(properties.PropertyError):
        await properties.remove("stage")
    await cli.drop_property(["never_existed"], yes=True)
    assert "registry entry absent" in capsys.readouterr().out
