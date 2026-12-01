import os
from collections.abc import Generator
from typing import Any
from uuid import uuid4

import boto3
import httpx
import pytest
from botocore.exceptions import ClientError

from repositories import DuplicateItemError, DynamoDBItemRepository

TABLE_NAME = os.environ.get("ITEMS_TABLE", "ItemsLocal")
DYNAMODB_ENDPOINT = os.environ.get("DYNAMODB_ENDPOINT_URL", "http://127.0.0.1:8000")
SAM_API_URL = os.environ.get("SAM_API_URL", "http://127.0.0.1:3000")


@pytest.fixture(scope="session")
def dynamodb_table() -> Generator[Any, None, None]:
    dynamodb = boto3.resource(
        "dynamodb",
        endpoint_url=DYNAMODB_ENDPOINT,
        region_name="us-east-1",
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "local"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "local"),
    )
    try:
        table = dynamodb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
        table = dynamodb.Table(TABLE_NAME)

    table.wait_until_exists()
    yield table
    table.delete()


@pytest.fixture(autouse=True)
def clear_table(dynamodb_table: Any) -> None:
    scan = dynamodb_table.scan(ProjectionExpression="#item_id", ExpressionAttributeNames={"#item_id": "id"})
    while True:
        with dynamodb_table.batch_writer() as batch:
            for record in scan.get("Items", []):
                batch.delete_item(Key={"id": record["id"]})
        last_key = scan.get("LastEvaluatedKey")
        if not last_key:
            break
        scan = dynamodb_table.scan(
            ProjectionExpression="#item_id",
            ExpressionAttributeNames={"#item_id": "id"},
            ExclusiveStartKey=last_key,
        )


@pytest.fixture(scope="session")
def api_client() -> Generator[httpx.Client, None, None]:
    with httpx.Client(base_url=SAM_API_URL, timeout=15) as client:
        yield client


def test_sam_lambda_runs_crud_against_dynamodb_local(api_client: httpx.Client) -> None:
    headers = {"x-api-key": "local-integration-key"}
    payload = {
        "name": "Integration item",
        "description": "Created through SAM local",
        "status": "active",
        "metadata": {"nested": {"enabled": True}},
    }

    created = api_client.post("/items", json=payload, headers=headers)
    assert created.status_code == 201
    item_id = created.json()["id"]

    patched = api_client.patch(
        f"/items/{item_id}",
        json={"status": "inactive", "metadata": {"nested": {"enabled": False}}},
        headers=headers,
    )
    assert patched.status_code == 200
    assert patched.json()["data"]["status"] == "inactive"
    assert patched.json()["data"]["metadata"] == {"nested": {"enabled": False}}

    fetched = api_client.get(f"/items/{item_id}")
    assert fetched.status_code == 200
    assert fetched.json()["data"]["status"] == "inactive"

    replaced = api_client.put(
        f"/items/{item_id}",
        json={"name": "Replaced", "description": "Full replacement", "status": "archived"},
        headers=headers,
    )
    assert replaced.status_code == 200
    assert replaced.json()["data"]["metadata"] == {}

    deleted = api_client.delete(f"/items/{item_id}", headers=headers)
    assert deleted.status_code == 204
    assert api_client.get(f"/items/{item_id}").status_code == 404


def test_dynamodb_local_enforces_repository_conditions(dynamodb_table: Any) -> None:
    repository = DynamoDBItemRepository(dynamodb_table)
    item_id = str(uuid4())
    payload = {"name": "Conditional", "description": "Condition check", "status": "active"}

    repository.create(item_id, payload)
    with pytest.raises(DuplicateItemError):
        repository.create(item_id, payload)

    missing_id = str(uuid4())
    assert repository.replace(missing_id, payload) is None
    assert repository.patch(missing_id, {"status": "inactive"}) is None
    assert repository.delete(missing_id) is False