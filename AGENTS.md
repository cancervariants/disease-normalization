# Repository guidance

The Disease Normalizer resolves disease names, aliases, and identifiers to concepts in the GA4GH Genomic Knowledge Model. Its public API uses FastAPI, and production data lives in DynamoDB.

Before making changes, read the relevant [architecture decision records](docs/adr/) and check whether each decision is proposed or accepted.

## Development commands

| Task | Command |
| --- | --- |
| Install the project with all optional dependencies | `uv sync --all-extras` |
| Run the test suite | `uv run pytest` |
| Apply lint fixes and format code | `uv run ruff check --fix && uv run ruff format` |

## Supported database backends

Currently, users can load data either with DynamoDB or Postgres, but Postgres is planned for deprecation. Local testing also makes use of ScyllaDB in place of DynamoDB, and no Dynamo operations should be used that aren't supported by ScyllaDB.

## Local databases and tests

Agents may run tests with the endpoint and test mode configured in `.env`. The application loads these settings automatically. When `DISEASE_NORM_TEST=True`, the configured database is safe to reset. Pytest drops and recreates it at session startup, even for a single selected test.

The developer starts and stops external database services, including PostgreSQL, DynamoDB Local, and ScyllaDB containers. If a test cannot reach its configured database, report the connection failure to the developer.

## Production data refreshes

We refresh production data a few times a year, on an irregular schedule. The service is offline during each refresh, and the refresh process has exclusive write access to DynamoDB. We apply schema changes manually.

After a failed refresh, we expect to roll back and retry or rerun the full refresh. Refresh code can assume a single writer and does not need to support partial recovery or provide migration scripts.

## API compatibility

The lab runs the [public disease HTTP API](https://search.cancervariants.org/disease/). The public VICC Meta-Knowledgebase and the internal VarCat service call the Python [QueryHandler](src/disease/query.py) directly.

Breaking changes are acceptable. Flag each one and identify the affected callers. Python API changes generally have a greater downstream impact than HTTP API changes.
