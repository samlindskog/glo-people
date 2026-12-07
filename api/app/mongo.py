from pymongo import ASCENDING, AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from app.config import get_settings
from app.property_specs import NORMALISABLE, SPECS

_client: AsyncMongoClient | None = None


def db() -> AsyncDatabase:
    global _client
    if _client is None:
        _client = AsyncMongoClient(get_settings().mongo_url, tz_aware=True)
    return _client[get_settings().mongo_db]


async def ensure_indexes() -> None:
    people = db().people
    await people.create_index([("source.file", ASCENDING), ("source.source_id", ASCENDING)],
                              unique=True,
                              partialFilterExpression={"source.source_id": {"$exists": True}})
    await people.create_index([("tier", ASCENDING)])
    await people.create_index([("name.v", ASCENDING)])
    # Every typed property is filtered and sorted on its normalised value (`norm.v`): the typed
    # values, the canonical keys of the identity lookups, and the folded keywords (name,
    # company, location…) that `contains` / `starts_with` scan — over index keys, not documents.
    for key, spec in SPECS.items():
        if spec.type in NORMALISABLE:
            await people.create_index([(f"{key}.norm.v", ASCENDING)])


async def close() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None
