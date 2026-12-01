import os
from functools import lru_cache
from typing import Annotated, Any
from uuid import uuid4

import boto3
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from mangum import Mangum
from pydantic import BaseModel, ConfigDict, Field, model_validator

from repositories import (
    DuplicateItemError,
    DynamoDBItemRepository,
    InvalidPaginationToken,
    ItemRepository,
)


class ItemData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    status: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class ItemPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    status: str | None = None
    metadata: dict[str, Any] | None = None

    @model_validator(mode="after")
    def reject_explicit_nulls(self) -> "ItemPatch":
        if any(getattr(self, field_name) is None for field_name in self.model_fields_set):
            raise ValueError("PATCH fields cannot be null")
        return self


class ItemRead(BaseModel):
    id: str
    data: ItemData


class ItemPage(BaseModel):
    items: list[ItemRead]
    next_token: str | None


@lru_cache
def get_repository() -> ItemRepository:
    table_name = os.environ.get("ITEMS_TABLE")
    if not table_name:
        raise RuntimeError("ITEMS_TABLE environment variable is required")
    dynamodb = boto3.resource(
        "dynamodb",
        region_name=os.environ.get("AWS_REGION"),
        endpoint_url=os.environ.get("DYNAMODB_ENDPOINT_URL") or None,
    )
    return DynamoDBItemRepository(dynamodb.Table(table_name))


app = FastAPI(title="Serverless REST API", version="1.0.0")


def verify_access(
    request: Request,
    x_api_key: Annotated[str | None, Header(alias="x-api-key")] = None,
) -> None:
    access_mode = os.environ.get("ACCESS_MODE", "api-key").lower()
    if access_mode == "api-key":
        if not x_api_key or not x_api_key.strip():
            raise HTTPException(status_code=401, detail="API key required")
        return

    if access_mode == "jwt":
        event = request.scope.get("aws.event", {})
        authorizer = event.get("requestContext", {}).get("authorizer", {})
        claims = authorizer.get("jwt", {}).get("claims")
        if not isinstance(claims, dict) or not claims:
            raise HTTPException(status_code=401, detail="JWT authorization required")
        return

    raise RuntimeError(f"Unsupported ACCESS_MODE: {access_mode}")


@app.get("/health")
@app.get("/healts")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/items",
    status_code=status.HTTP_201_CREATED,
    response_model=ItemRead,
    dependencies=[Depends(verify_access)],
)
async def create_item(
    data: ItemData,
    repository: ItemRepository = Depends(get_repository),
) -> dict[str, Any]:
    try:
        return repository.create(str(uuid4()), data.model_dump())
    except DuplicateItemError as error:
        raise HTTPException(status_code=409, detail="Item already exists") from error


@app.get("/items", response_model=ItemPage)
async def list_items(
    limit: int = Query(default=25, ge=1, le=100),
    next_token: str | None = None,
    repository: ItemRepository = Depends(get_repository),
) -> ItemPage:
    try:
        items, cursor = repository.list(limit, next_token)
    except InvalidPaginationToken as error:
        raise HTTPException(status_code=400, detail="Invalid next_token") from error
    return ItemPage(items=items, next_token=cursor)


@app.get("/items/{item_id}", response_model=ItemRead)
async def get_item(item_id: str, repository: ItemRepository = Depends(get_repository)) -> dict[str, Any]:
    item = repository.get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


@app.put(
    "/items/{item_id}",
    response_model=ItemRead,
    dependencies=[Depends(verify_access)],
)
async def replace_item(
    item_id: str,
    data: ItemData,
    repository: ItemRepository = Depends(get_repository),
) -> dict[str, Any]:
    item_data = data.model_dump()
    if os.environ.get("ALLOW_CLIENT_ID_UPSERT", "false").lower() == "true":
        return repository.upsert(item_id, item_data)

    item = repository.replace(item_id, item_data)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


@app.patch(
    "/items/{item_id}",
    response_model=ItemRead,
    dependencies=[Depends(verify_access)],
)
async def patch_item(
    item_id: str,
    changes: ItemPatch,
    repository: ItemRepository = Depends(get_repository),
) -> dict[str, Any]:
    item = repository.patch(item_id, changes.model_dump(exclude_unset=True))
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return item


@app.delete(
    "/items/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(verify_access)],
)
async def delete_item(item_id: str, repository: ItemRepository = Depends(get_repository)) -> Response:
    if not repository.delete(item_id):
        raise HTTPException(status_code=404, detail="Item not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


handler = Mangum(app)