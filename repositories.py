import base64
import binascii
import json
from copy import deepcopy
from typing import Any, Protocol

from botocore.exceptions import ClientError


class InvalidPaginationToken(ValueError):
    pass


class DuplicateItemError(Exception):
    pass


class ItemRepository(Protocol):
    def create(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]: ...

    def get(self, item_id: str) -> dict[str, Any] | None: ...

    def list(self, limit: int, next_token: str | None) -> tuple[list[dict[str, Any]], str | None]: ...

    def replace(self, item_id: str, data: dict[str, Any]) -> dict[str, Any] | None: ...

    def upsert(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]: ...

    def patch(self, item_id: str, changes: dict[str, Any]) -> dict[str, Any] | None: ...

    def delete(self, item_id: str) -> bool: ...


def encode_token(key: dict[str, Any] | None) -> str | None:
    if not key:
        return None
    raw = json.dumps(key, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_token(token: str | None) -> dict[str, Any] | None:
    if token is None:
        return None
    try:
        padded = token + "=" * (-len(token) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        key = json.loads(decoded)
    except (ValueError, binascii.Error, json.JSONDecodeError, UnicodeDecodeError) as error:
        raise InvalidPaginationToken from error
    if not isinstance(key, dict) or not key:
        raise InvalidPaginationToken
    return key


class DynamoDBItemRepository:
    def __init__(self, table: Any) -> None:
        self.table = table

    @staticmethod
    def _record(item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        return {"id": item_id, "data": data}

    @staticmethod
    def _decode(record: dict[str, Any]) -> dict[str, Any]:
        stored_data = record["data"]
        data = json.loads(stored_data) if isinstance(stored_data, str) else stored_data
        return {"id": record["id"], "data": data}

    def create(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        try:
            self.table.put_item(
                Item=self._record(item_id, data),
                ConditionExpression="attribute_not_exists(id)",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise DuplicateItemError from error
            raise
        return {"id": item_id, "data": deepcopy(data)}

    def get(self, item_id: str) -> dict[str, Any] | None:
        record = self.table.get_item(Key={"id": item_id}).get("Item")
        return self._decode(record) if record else None

    def list(self, limit: int, next_token: str | None) -> tuple[list[dict[str, Any]], str | None]:
        query: dict[str, Any] = {"Limit": limit}
        start_key = decode_token(next_token)
        if start_key:
            query["ExclusiveStartKey"] = start_key
        result = self.table.scan(**query)
        return (
            [self._decode(record) for record in result.get("Items", [])],
            encode_token(result.get("LastEvaluatedKey")),
        )

    def replace(self, item_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        try:
            self.table.put_item(
                Item=self._record(item_id, data),
                ConditionExpression="attribute_exists(id)",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise
        return {"id": item_id, "data": deepcopy(data)}

    def upsert(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        record = self._record(item_id, data)
        self.table.put_item(Item=record)
        return deepcopy(record)

    def patch(self, item_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        expression_names = {"#data": "data"}
        expression_values: dict[str, Any] = {}

        if changes:
            set_parts: list[str] = []
            for index, (key, value) in enumerate(changes.items(), start=1):
                field_name = f"#field{index}"
                field_value = f":value{index}"
                expression_names[field_name] = key
                expression_values[field_value] = value
                set_parts.append(f"#data.{field_name} = {field_value}")
            update_expression = "SET " + ", ".join(set_parts)
        else:
            update_expression = "SET #data = if_not_exists(#data, :empty)"
            expression_values[":empty"] = {}

        try:
            result = self.table.update_item(
                Key={"id": item_id},
                UpdateExpression=update_expression,
                ConditionExpression="attribute_exists(id)",
                ExpressionAttributeNames=expression_names,
                ExpressionAttributeValues=expression_values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise

        record = result.get("Attributes")
        return self._decode(record) if record else None

    def delete(self, item_id: str) -> bool:
        try:
            self.table.delete_item(
                Key={"id": item_id},
                ConditionExpression="attribute_exists(id)",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True


class InMemoryItemRepository:
    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}

    def create(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        if item_id in self._items:
            raise DuplicateItemError
        return self.upsert(item_id, data)

    def get(self, item_id: str) -> dict[str, Any] | None:
        item = self._items.get(item_id)
        return deepcopy(item) if item else None

    def list(self, limit: int, next_token: str | None) -> tuple[list[dict[str, Any]], str | None]:
        start_key = decode_token(next_token)
        item_ids = sorted(self._items)
        if start_key:
            last_id = start_key.get("id")
            if not isinstance(last_id, str):
                raise InvalidPaginationToken
            item_ids = [item_id for item_id in item_ids if item_id > last_id]

        page_ids = item_ids[:limit]
        next_page = item_ids[limit:]
        cursor = encode_token({"id": page_ids[-1]}) if next_page and page_ids else None
        return [deepcopy(self._items[item_id]) for item_id in page_ids], cursor

    def replace(self, item_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        if item_id not in self._items:
            return None
        return self.upsert(item_id, data)

    def upsert(self, item_id: str, data: dict[str, Any]) -> dict[str, Any]:
        item = {"id": item_id, "data": deepcopy(data)}
        self._items[item_id] = item
        return deepcopy(item)

    def patch(self, item_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        item = self._items.get(item_id)
        if item is None:
            return None
        item["data"].update(deepcopy(changes))
        return deepcopy(item)

    def delete(self, item_id: str) -> bool:
        return self._items.pop(item_id, None) is not None