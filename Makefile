PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
SAM_API_URL ?= http://127.0.0.1:3000

.PHONY: test-unit test-integration

test-unit:
	$(PYTHON) -m pytest -q tests/test_api.py

test-integration:
	@set -eu; \
	docker compose up -d dynamodb-local; \
	cleanup() { \
		if [ -n "$${sam_pid:-}" ]; then kill "$$sam_pid" 2>/dev/null || true; wait "$$sam_pid" 2>/dev/null || true; fi; \
		docker compose down; \
	}; \
	trap cleanup EXIT INT TERM; \
	sam build; \
	AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_DEFAULT_REGION=us-east-1 sam local start-api --port 3000 --docker-network serverless-backend-local --env-vars tests/integration/env.json --parameter-overrides DynamoDbEndpointUrl=http://dynamodb-local:8000 > .aws-sam/local-api.log 2>&1 & \
	sam_pid=$$!; \
	curl --retry 30 --retry-connrefused --retry-all-errors --retry-delay 1 --retry-max-time 60 --silent --show-error --fail $(SAM_API_URL)/health >/dev/null; \
	SAM_API_URL=$(SAM_API_URL) DYNAMODB_ENDPOINT_URL=http://127.0.0.1:8000 ITEMS_TABLE=ItemsLocal AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_DEFAULT_REGION=us-east-1 $(PYTHON) -m pytest -q tests/integration