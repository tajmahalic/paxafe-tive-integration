# PAXAFE Tive Integration API

Receives Tive IoT tracker webhooks, validates and transforms them into PAXAFE sensor and
location records, and stores them in PostgreSQL. Processing is asynchronous: the webhook
stores the raw payload and enqueues its ID on SQS, and a worker transforms and stores it.

## Live deployment

- **API:** https://paxafe-tive-api.onrender.com. `GET /health` needs no key. A test key
  is supplied with the submission.
- **Mock sender:** https://paxafe-mock-sender.vercel.app
  (repo: [paxafe-mock-sender](https://github.com/tajmahalic/paxafe-mock-sender)).
- Hosting: a Render web service and background worker, private Render Postgres 16, and
  AWS SQS with a DLQ (`render.yaml`, `deploy/sqs.yaml`). What was verified on the hosted
  stack is in [TEST_MATRIX "Hosted verification"](docs/TEST_MATRIX.md#hosted-verification-phase-7-2026-12-20).

To send all 13 samples to the hosted API and wait for each one to settle:

```bash
make install
uv run python scripts/send_samples.py --base-url https://paxafe-tive-api.onrender.com --poll-timeout 90
```

The script asks for the 478 and 999 keys without echoing them, or reads them from
`PAXAFE_API_KEY_478` and `PAXAFE_API_KEY_999`. The hosted database already holds earlier
runs, so re-sent samples settle as `duplicate` or `conflict` instead of `processed`.

## Documentation

| Doc | What it covers |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, data flow, state machine, transactions, recovery, deployment |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Decisions and every assumption, with the reasoning (ADR-001 to ADR-031) |
| [docs/TEST_MATRIX.md](docs/TEST_MATRIX.md) | Expected behaviour per sample and edge case, and the hosted verification |

## Key assumptions

Each one is explained in [docs/DECISIONS.md](docs/DECISIONS.md).

- The API key decides the account. A payload `AccountId` that differs is `rejected`, and
  a missing one falls back to the key's account (ADR-018).
- For a device and timestamp, the earliest-received reading wins. Later readings with
  different values are recorded as conflicts, never overwrites. Identical repeats are
  duplicates (ADR-008, ADR-009).
- Tive may retry. The payload is stored before the `202`, and processing is idempotent
  (ADR-001, ADR-007).
- Clean numeric strings such as `"10.5"` are converted with a warning (ADR-013).
- Rounding is half away from zero, on exact decimals (ADR-014).
- Probe values `327.67` and `-32768` are fault codes, so the probe temperature is stored
  as null with a warning (ADR-015).
- Location accuracy: up to 50 m is High, up to 500 m is Medium, above that is Low
  (ADR-016).
- `FormattedAddress` is parsed as a US-style comma address, best effort (ADR-017).
- When `EntryTimeUtc` disagrees with `EntryTimeEpoch`, the epoch wins, with a warning
  (ADR-012).
- The body is parsed whatever its `Content-Type` (ADR-031).

## Requirements

- Python 3.12 via [uv](https://docs.astral.sh/uv/) (`brew install uv`)
- Docker with Compose v2 (on macOS, e.g. [Colima](https://github.com/abiosoft/colima): `colima start`)
- GNU Make

## Quick start

```bash
make install   # uv sync --locked; creates .env from .env.example if missing
make up        # Postgres 16 + ElasticMQ, waits until databases and queues are ready
make migrate   # create the tables (safe to re-run)
make key ACCOUNT=478 NAME=me   # prints an API key once
make api       # the API at http://localhost:8000 (or `make api-up` for Docker)
make check     # lint + unit + integration tests
```

## Commands

| Command | What it does |
|---|---|
| `make install` | Install locked dependencies; create `.env` if missing |
| `make up` / `make down` | Start / stop local services (data kept) |
| `make reset` | Stop services and delete local data |
| `make services` | Check databases and queues without starting anything |
| `make logs` | Follow service logs |
| `make test` | All tests (integration tests need `make up`) |
| `make test-unit` | Unit tests only, no services needed |
| `make test-integration` | Integration tests only |
| `make lint` / `make format` | Ruff lint + format check / auto-format |
| `make check` | Lint and all tests; must pass before anything is called done |
| `make migrate` | Apply `migrations/*.sql` to `DATABASE_URL`; skips applied files, refuses edited ones |
| `make key ACCOUNT=478 NAME=reviewer` | Create an API key (and the account if new); prints the key once, stores only its SHA-256 |
| `make api` | Run the API on the host at http://localhost:8000 with reload |
| `make api-up` | Build and run the API in Docker (migrates on start) at http://localhost:8000 |

## Local services

| Service | Host address | Notes |
|---|---|---|
| Postgres 16 | `localhost:5433` | user/password `paxafe`/`paxafe`; databases `paxafe` (dev) and `paxafe_test` (tests) |
| ElasticMQ (SQS) | `localhost:9324` | queues `tive-ingest` → DLQ `tive-ingest-dlq`, and test copies `tive-ingest-test` → `tive-ingest-test-dlq` |
| ElasticMQ UI | `localhost:9325` | queue inspection |

Queue settings (`docker/elasticmq.conf`) mirror production: 60 s visibility timeout, 20 s
long polling, dead-letter after 5 receives. `SQS_MAX_RECEIVES` must match, and a test
checks that it does. Ports are bound to `127.0.0.1` only. The local credentials are for
development only.

### Integration-test safety

Integration tests purge queues and write to the database, so they **never** use the app's
`DATABASE_URL`, `SQS_QUEUE_URL` or AWS credentials (`tests/integration/safety.py`):

- Targets come only from `TEST_DATABASE_URL` (default `postgresql://paxafe:paxafe@localhost:5433/paxafe_test`)
  and `TEST_SQS_ENDPOINT_URL` (default `http://localhost:9324`).
- Hosts must be loopback, the database must be `paxafe_test`, and queue URLs are rechecked before
  every purge. Anything else stops the run before a client or connection is created.
- The database URL is checked as psycopg itself parses it: no query parameters (they can
  override the host or database), exactly one loopback host, and `PGHOSTADDR` / `PGSERVICE` /
  `PGSERVICEFILE` must be unset. After connecting, the server address and database name are
  checked again.
- AWS credentials are fixed dummy values, so boto3 can't fall back to real credentials in
  the environment or `~/.aws`.

If services are down, integration tests fail (not skip) with a hint to run `make up`.

## Configuration

All settings come from environment variables (or `.env`). See [.env.example](.env.example).
Missing or invalid values stop startup with one error listing every problem.

| Variable | Required | Default |
|---|---|---|
| `DATABASE_URL` | yes | |
| `SQS_QUEUE_URL` | yes | |
| `SQS_DLQ_URL` | no | |
| `AWS_REGION` | no | `us-east-1` |
| `AWS_ENDPOINT_URL` | no (local only) | |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | no (local dummy values; real ones via env in production) | |
| `MAX_BODY_BYTES` | no | `65536` |
| `SQS_MAX_RECEIVES` | no | `5` |
| `LOG_LEVEL` | no | `INFO` |

## Layout

```
app/
  config.py      settings and validation
  api/           webhook, status and health endpoints
  logs.py        JSON log lines with request ids
  transform/     pure Tive -> PAXAFE transformation
  worker/        SQS worker and sweeper
  db/            migrations runner; all SQL (repo.py)
  api_keys.py    API key format and hashing
  messaging/     SQS client ("messaging" avoids shadowing stdlib `queue`)
migrations/      numbered SQL migrations: the authoritative schema
scripts/         service check, migrate, create_api_key
tests/
  unit/          no services needed
  integration/   real Postgres + ElasticMQ
  fixtures/supplied/  byte-identical copies of the exercise files, verified by SHA256SUMS
docker/          Postgres init script, ElasticMQ queue config
deploy/          SQS queue, DLQ and IAM (CloudFormation); render.yaml is the Render Blueprint
docs/            architecture, decisions, test matrix
```

## HTTP API

Every request needs `x-api-key: pxk_…` (from `make key`). The key decides the account.

| Endpoint | Answers |
|---|---|
| `POST /api/webhook/tive` | `202 {"ingest_event_id", "status": "queued"\|"received", "status_url"}`; `400` not a JSON object or not storable; `401` key; `413` over 64 KiB; `503` database down |
| `GET /api/ingestions/{id}` | `200` the event's status, outcomes, errors, warnings, records, conflicts; `404` unknown or another account's; `401` key |
| `GET /health` | `200` if Postgres answers, else `503`. No key needed |

```bash
curl -s -X POST localhost:8000/api/webhook/tive -H "x-api-key: $KEY" --data @payload.json
curl -s localhost:8000/api/ingestions/<id> -H "x-api-key: $KEY"
```

`received` means the payload is committed and enqueue was not confirmed within the
webhook's budget. The webhook uses one SQS attempt and waits up to 2 seconds after
the commit, stopping by 8 seconds from handler entry. A send may still complete
after the response. The sweeper retries unconfirmed events, and the worker
handles repeat delivery by ingestion ID. Use the status URL to poll; don't resend.
Errors look like `{"error": {"code", "message"}, "request_id"}`, and every response has
an `X-Request-ID` header that matches the log lines. Details: [ARCHITECTURE §4](docs/ARCHITECTURE.md), ADR-031.

## Transformation

`app/transform` is a pure function from a Tive payload to a structured result. It has no
database, queue, HTTP or clock access, and a test enforces that.

```python
from app.transform import loads, transform

result = transform(loads(body))  # loads keeps decimals exact; refuses NaN and duplicate keys
result.identity_errors  # shared failure: neither part was built
result.sensor, result.sensor_errors  # SensorRecord (pydantic), or None and why
result.location, result.location_errors  # LocationRecord (pydantic), or None and why
result.probe_temperature, result.shipment_id  # our extra columns, beside the records
result.warnings  # values coerced, converted or set to null

result.sensor.temperature  # e.g. Decimal("10.08")
result.sensor.model_dump()  # dict with exact Decimals (for Postgres)
result.sensor.model_dump_json()  # JSON with numbers, as the px schema expects
```

Pydantic models sit at both edges (ADR-028). `app/transform/payload.py` reads the Tive
payload into `TivePayload`, using Tive's field names; each field declares whether a bad
value rejects the message, invalidates one part, or becomes null with a warning.
`app/transform/models.py` holds the output records (`SensorRecord`, `LocationRecord`),
which mirror the supplied px JSON Schemas. Tests tie each model to its supplied schema. Rounding is half away from zero on exact decimals. Mapping tables are at the top
of `sensor.py` and `location.py`, and every threshold or assumption is in `rules.py`.

## Test fixtures

`tests/fixtures/supplied/` holds unmodified copies of the exercise's sample payloads
and JSON schemas. `SHA256SUMS` records their hashes, and a unit test fails if any copy
changes. Never edit these files: write new test payloads in the tests themselves.


## Run the worker locally

After `make up` and `make migrate`, run `make worker` in a separate terminal from
`make api`. The worker long-polls SQS and runs the sweeper once a minute. Stop it
with Ctrl-C. A webhook response of `received` still carries a pollable ID. The
sweeper attempts to enqueue unconfirmed events after two minutes and recover
stranded queued or processing events after 15 minutes. Failed deliveries stay
unacknowledged so the queue's redrive policy can move them to its DLQ.


## Sender smoke test

From this repository, run:

```bash
make install
make pipeline-up
make key ACCOUNT=478 NAME=local-sender
make key ACCOUNT=999 NAME=local-sender
uv run python scripts/send_samples.py --base-url http://127.0.0.1:8000
```

Use `http://127.0.0.1:8000` as the sender's local API base URL. Store the two
printed keys securely. The script reads `PAXAFE_API_KEY_478` and
`PAXAFE_API_KEY_999` from the environment or prompts without echoing them. It
submits all 13 fixtures under account 478 and repeats sample #10 under account
999. It prints each terminal status and ingestion ID. Reusing a database can
produce duplicate or conflict outcomes because it retains earlier readings.
To stop the complete stack while keeping its data, run
`docker compose --profile api --profile worker down`.

Run `make up && make check` to exercise the separate test database and queues.
The end-to-end test checks the 14 submissions through HTTP and a separate worker
process, then sends the worker SIGTERM and checks its exit code.
