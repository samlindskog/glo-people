from typing import Annotated

from fastapi import APIRouter, Depends

from app import people, properties
from app.auth import Principal, require

router = APIRouter(prefix="/api", tags=["properties"])

Reader = Annotated[Principal, Depends(require("people:read"))]


@router.get("/properties")
async def list_properties(_: Reader) -> list[properties.Property]:
    """Tool: the property catalog with coverage (the counts may be up to ten minutes old; the
    CLI's `properties` command scans exactly). Read-only: properties are created by imports and
    the storage agent, typed in source code (app.property_specs)."""
    return await properties.catalog(await people.coverage(max_age_s=people.COVERAGE_MAX_AGE_S))
