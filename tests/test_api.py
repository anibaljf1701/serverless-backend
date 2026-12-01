from collections.abc import Generator
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app import DynamoItemStore, app, decode_token, get_store


class MemoryItemStore:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def create(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        item = {"id": item_id, "data": data.copy()}
        self.items[item_id] = item
        return item

    def get(self, item_id: str) -> dict[str, Any] | None:
        return self.items.get(item_id)

    def list(
        self,
        limit: int,
        _next_token: str | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        decode_token(_next_token)
        return list(self.items.values())[:limit], None

    def replace(self, item_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        if item_id not in self.items:
            return None
        self.items[item_id] = {"id": item_id, "data": data.copy()}
        return self.items[item_id]

    def upsert(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        self.items[item_id] = {"id": item_id, "data": data.copy()}
        return self.items[item_id]

    def patch(self, item_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        if item_id not in self.items:
            return None
        self.items[item_id]["data"].update(changes)
        return self.items[item_id]

    def delete(self, item_id: str) -> bool:
        return self.items.pop(item_id, None) is not None


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    monkeypatch.setenv("ALLOW_CLIENT_ID_UPSERT", "false")
    store = MemoryItemStore()
    app.dependency_overrides[get_store] = lambda: store
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_generic_item_crud(client: TestClient) -> None:
    payload = {
        "name": "Example",
        "description": "Example item",
        "status": "active",
        "metadata": {"nested": {"enabled": True}, "quantity": 3},
    }
    created = client.post("/items", json=payload)
    assert created.status_code == 201
    item_id = created.json()["id"]
    assert created.json() == {"id": item_id, "data": payload}

    found = client.get(f"/items/{item_id}")
    assert found.status_code == 200
    assert found.json()["data"] == payload

    listed = client.get("/items")
    assert [item["id"] for item in listed.json()["items"]] == [item_id]

    patch = {"status": "inactive", "metadata": {"quantity": 2, "active": True}}
    patched = client.patch(f"/items/{item_id}", json=patch)
    assert patched.status_code == 200
    assert patched.json()["data"] == {**payload, **patch}

    replacement = {"name": "Replacement", "description": "Replaced", "status": "archived"}
    replaced = client.put(f"/items/{item_id}", json=replacement)
    assert replaced.status_code == 200
    assert replaced.json()["data"] == {**replacement, "metadata": {}}

    deleted = client.delete(f"/items/{item_id}")
    assert deleted.status_code == 204
    assert client.get(f"/items/{item_id}").status_code == 404


@pytest.mark.parametrize("path", ["/health", "/healts"])
def test_health_endpoint(path: str, client: TestClient) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_missing_item_returns_not_found(client: TestClient) -> None:
    assert client.get("/items/missing").status_code == 404
    valid_item = {"name": "Missing", "description": "Not stored", "status": "active"}
    assert client.put("/items/missing", json=valid_item).status_code == 404
    assert client.patch("/items/missing", json={}).status_code == 404
    assert client.delete("/items/missing").status_code == 404


def test_create_rejects_unknown_root_fields_but_accepts_metadata(client: TestClient) -> None:
    payload = {
        "name": "Example",
        "description": "Example item",
        "status": "active",
        "metadata": {"custom_attribute": "allowed"},
        "unexpected": "rejected",
    }

    response = client.post("/items", json=payload)

    assert response.status_code == 422


def test_create_requires_standard_fields_and_defaults_metadata(client: TestClient) -> None:
    response = client.post(
        "/items",
        json={"name": "Example", "description": "Example item", "status": "active"},
    )

    assert response.status_code == 201
    assert response.json()["data"]["metadata"] == {}


def test_patch_rejects_unknown_fields_and_null_values(client: TestClient) -> None:
    created = client.post(
        "/items",
        json={"name": "Example", "description": "Example item", "status": "active"},
    )
    item_id = created.json()["id"]

    unknown_field = client.patch(f"/items/{item_id}", json={"unexpected": True})
    null_value = client.patch(f"/items/{item_id}", json={"name": None})

    assert unknown_field.status_code == 422
    assert null_value.status_code == 422


def test_put_creates_missing_item_when_client_id_upsert_enabled(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOW_CLIENT_ID_UPSERT", "true")

    response = client.put(
        "/items/client-id",
        json={"name": "Created", "description": "New item", "status": "active"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": "client-id",
        "data": {
            "name": "Created",
            "description": "New item",
            "status": "active",
            "metadata": {},
        },
    }

    replaced = client.put(
        "/items/client-id",
        json={"name": "Replaced", "description": "Updated item", "status": "inactive"},
    )
    assert replaced.status_code == 200
    assert replaced.json()["data"]["name"] == "Replaced"


def test_invalid_next_token_returns_bad_request(client: TestClient) -> None:
    response = client.get("/items", params={"next_token": "%%%"})
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid next_token"}


def test_dynamo_patch_uses_atomic_update_expression() -> None:
    table = Mock()
    table.update_item.return_value = {
        "Attributes": {"id": "item-1", "data": {"name": "Updated", "quantity": 2}}
    }
    store = DynamoItemStore(table)

    result = store.patch("item-1", {"name": "Updated", "quantity": 2})

    assert result == {"id": "item-1", "data": {"name": "Updated", "quantity": 2}}
    table.get_item.assert_not_called()
    update_args = table.update_item.call_args.kwargs
    assert update_args["UpdateExpression"] == (
        "SET #data.#field1 = :value1, #data.#field2 = :value2"
    )
    assert update_args["ExpressionAttributeNames"] == {
        "#data": "data",
        "#field1": "name",
        "#field2": "quantity",
    }
    assert update_args["ExpressionAttributeValues"] == {
        ":value1": "Updated",
        ":value2": 2,
    }


def test_dynamo_patch_missing_item_returns_none() -> None:
    table = Mock()
    table.update_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
    )

    assert DynamoItemStore(table).patch("missing", {"name": "Updated"}) is None


def test_dynamo_upsert_does_not_require_existing_item() -> None:
    table = Mock()
    store = DynamoItemStore(table)

    result = store.upsert("client-id", {"name": "Created"})

    assert result == {"id": "client-id", "data": {"name": "Created"}}
    table.put_item.assert_called_once_with(Item={"id": "client-id", "data": {"name": "Created"}})