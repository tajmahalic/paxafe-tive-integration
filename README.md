# PAXAFE Tive Integration API

Receives Tive IoT tracker webhooks, validates and transforms them into PAXAFE sensor and
location records (the supplied px schemas), and stores them in PostgreSQL. The webhook
saves the raw payload and answers `202` at once; a worker transforms and stores it
asynchronously, and a status endpoint reports exactly what happened.

| | |
|---|---|
| **API** | https://paxafe-tive-api.onrender.com |
| **Swagger** | https://paxafe-tive-api.onrender.com/docs (OpenAPI: `/openapi.json`) |
| **Mock sender** | https://paxafe-mock-sender.vercel.app ([repo](https://github.com/tajmahalic/paxafe-mock-sender)) |
| **Test API keys** | Supplied with the submission (one for account 478, one for 999) |

> The API runs on Render's free plan: after 15 idle minutes the first request takes about a
> minute while it wakes. `GET /health` is a good way to wake it.

## Five-minute tour

1. Open **Swagger**, click **Authorize**, paste the 478 key.
2. `POST /api/webhook/tive` → **Try it out** → pick an example (supplied samples 1, 7, 11)
   → Execute. You get `202` with an `ingest_event_id` and a `status_url`. The hosted demo
   accounts already hold the supplied samples, so to see `processed` first give the
   example a new time: change `EntryTimeEpoch` and `EntryTimeUtc` together (changing only
   the epoch also works, with a `utc_mismatch` warning). An unchanged sample settles as
   `duplicate`.
3. `GET /api/ingestions/{event_id}` with that id: within a second or two `status` becomes
   terminal, and the body shows the stored `sensor` and `location` records, per-record
   `outcomes`, grouped `errors`, `warnings` and `conflicts`.
4. Send the same body again: `duplicate`. Change only `Temperature.Celsius` (by at least
   0.01) and send it again: `conflict`, with the differing fields listed.
5. Try the same `event_id` with the 999 key: `404` (other accounts' events are invisible).
   Without a key: `401`.
6. Or use the **mock sender**, which generates schema-valid Tive payloads (or replays the
   samples), sends them and shows each result.

From a terminal, `scripts/send_samples.py` sends all 13 supplied samples and prints each
outcome (see [Run the samples](#run-the-samples)).

## Architecture

```mermaid
flowchart LR
    Tive["Tive / mock sender"] -->|"POST /api/webhook/tive<br/>x-api-key"| API["FastAPI web service"]
    API -->|"T1: raw payload, commit"| PG[("PostgreSQL<br/>source of truth")]
    API -->|"event id only"| SQS[["SQS queue"]]
    SQS --> W["Worker + sweeper"]
    W -->|"transform, store records,<br/>reconcile duplicates/conflicts"| PG
    SQS -->|"after 5 receives"| DLQ[["DLQ"]]
    Client["Sender / client"] -->|"GET /api/ingestions/{id}"| API
```

**Why this shape.**
- **Never lose a delivery.** The raw payload is committed to Postgres *before* the `202`.
  Everything after that (queueing, transformation, storage) can fail and be retried from
  the stored payload. The webhook does not validate payload *contents*: a payload with bad
  readings is still accepted and stored, and the result says why it was rejected or only
  partly stored (ADR-020).
- **Answer fast, process asynchronously.** Tive's sender has a deadline; transformation and
  reconciliation take locks and can be slow under contention, so they happen in a worker.
- **Postgres is the source of truth; SQS carries only event ids** (the claim-check
  pattern). A message can always be re-derived from the database, and a payload never
  sits only in a queue (ADR-002).
- **The transformation is a pure function** (`app/transform/`): no database, queue, HTTP
  or clock. It is tested exhaustively on its own, and a test enforces the purity.
- **Every status change is a conditional `UPDATE … WHERE status IN (…)`**, and every
  attempt carries a fencing token (`attempts`), so a slow or stale actor can never undo a
  newer result.

Full design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Every decision and assumption,
with its reasoning: [docs/DECISIONS.md](docs/DECISIONS.md).

## Processing and status semantics

`POST /api/webhook/tive` answers `202` with `status`:
- `queued`: the event id is on SQS;
- `received`: the payload is saved but SQS did not confirm within the webhook's budget
  (2 s after the commit). The sweeper, which runs every 60 s, enqueues events left
  `received` for 2 minutes, so normally within about 3 minutes, provided the worker,
  Postgres and SQS are healthy and the sweeper isn't already busy with a backlog. Usually
  the abandoned send completes within seconds anyway. **Do not
  resend**: the event is already safe.

`GET /api/ingestions/{id}` returns one of:

| Status | Meaning | Terminal |
|---|---|---|
| `received`, `queued`, `processing` | pending | no |
| `processed` | records stored (or identical to stored ones), none in conflict | yes |
| `partial` | one record invalid (see `errors`), the other stored | yes |
| `duplicate` | same readings as an event already stored for this device and time | yes |
| `conflict` | different readings from the stored ones; the earlier reading is kept | yes |
| `rejected` | unusable identity (device, time) or `AccountId` ≠ key's account, or both records invalid | yes |
| `failed` | processing raised an error on all 5 deliveries (the message then goes to the DLQ), or the sweeper gave up after 10 attempts | yes |

Sensor and location are judged independently: a payload with a valid location and an
out-of-range temperature stores the location and reports the temperature error. Values that
are coerced or nulled (for example a numeric string, or a probe fault code) are kept with a
`warning`. Reconciliation can still move a terminal event between `processed`, `partial`,
`duplicate` and `conflict` when an *earlier* reading for the same device and time arrives
later (below).

## Idempotency, duplicates and conflicts

- **Natural key** for a reading: `(account_id, provider, device_imei, timestamp_ms)`, a
  unique constraint on `sensor_readings` and on `location_readings`.
- **Earliest-received wins.** If several events carry the same key, the one *received*
  first (a database sequence, not the clock) owns the stored reading, whatever order the
  workers process them in. Later identical events are `duplicate`; later different ones
  are `conflict`, and `reading_conflicts` records which fields differ. Nothing is
  overwritten by a later delivery (ADR-008, ADR-009).
- **Redelivery is harmless.** SQS may deliver twice; a worker that crashes mid-way rolls
  back. Re-processing the same event produces the same rows.
- These rules are tested in every processing order (all permutations), with competing
  transactions held open deliberately, and with two real worker processes, one of them
  killed before commit ([docs/TEST_MATRIX.md](docs/TEST_MATRIX.md)).

## Failure recovery

| Failure | What happens |
|---|---|
| SQS down or slow at webhook time | `202 received`; the sweeper (every 60 s) enqueues events left `received` for 2 minutes: normally within about 3 minutes while the worker, Postgres and SQS are healthy; longer if any is down or a backlog is being worked through |
| Postgres down | `503`, nothing saved; the sender should retry. `/health` reports it |
| Worker crashes mid-event | Its transaction rolls back; the message reappears after the 60 s visibility timeout and is processed again |
| Worker hangs or a message is lost | The sweeper re-enqueues events stuck in `queued` or `processing` for 15 minutes |
| An event keeps failing | Left unacknowledged and retried; on the 5th receive the worker marks it `failed` and SQS moves the message to the DLQ |
| An event keeps getting stranded | The sweeper marks it `failed` after 10 attempts instead of re-enqueuing it forever |
| A stale worker finishes late | Its commit is refused: `attempts` no longer matches (fencing) |

The DLQ redrive was verified on the hosted SQS queue (5 receives, then the DLQ, then an
operator redrive back).

## Database design and tenant isolation

Tables (`migrations/001_init.sql`, the authoritative schema):

| Table | Holds |
|---|---|
| `accounts`, `api_keys` | tenants; keys stored only as SHA-256, with a 12-character prefix for logs, and `revoked_at` |
| `ingest_events` | every delivery: raw payload (jsonb, exact numbers), status, attempts, outcomes, errors, warnings |
| `sensor_readings`, `location_readings` | one row per natural key, with the event that owns it |
| `reading_conflicts` | which later event disagreed with which stored one, and on which fields |

- **The API key decides the account**, never the payload. A payload `AccountId` that
  differs from the key's account is `rejected`; a missing one uses the key's (ADR-018).
- **`account_id` is a required column on every table.** The natural keys are scoped by
  tenant: `UNIQUE (account_id, provider, device_imei, timestamp_ms)` on `sensor_readings`
  and on `location_readings`, and the lookup indexes for natural keys and an account's
  events start with `account_id`. The other unique keys are on globally unique values
  (surrogate ids, `key_hash`, `receive_seq`), and the sweeper's indexes are operational
  ones on `status`/timestamps across all accounts.
- **Composite foreign keys keep links inside one account:** events reference
  `api_keys (account_id, id)`, readings reference `ingest_events (account_id, id,
  receive_seq)`, and `reading_conflicts` references `ingest_events (account_id, id)` for
  both events. A row in one account can't point at another account's key or event.
  Another account's event id gets the same `404` as an unknown one.
- **Exact numbers.** Payloads are parsed with exact decimals and stored as jsonb/numeric;
  nothing goes through a float. Rounded px values use `numeric(19, places)`; coordinates
  are unrounded `numeric`. Responses write the same digits back (`0.990`, not `0.99`).
- **The database checks what the code checks.** CHECK constraints repeat the px enums,
  ranges and the status state machine (a trigger allows only legal transitions), so a bug
  cannot store an invalid row.

## Transformation rules and assumptions

The mapping tables are at the top of `app/transform/sensor.py` and `location.py`; every
threshold is a named constant in `app/transform/rules.py`. The main assumptions, each
explained in [docs/DECISIONS.md](docs/DECISIONS.md):

- Rounding follows the px precision, half away from zero, on exact decimals (ADR-014).
- Clean numeric strings such as `"10.5"` are accepted with a warning (ADR-013).
- `EntryTimeEpoch` in seconds is converted to milliseconds; when `EntryTimeUtc`
  disagrees, the epoch wins with a warning (ADR-012).
- Probe values `327.67` and `-32768` are Tive fault codes, stored as null with a warning
  (ADR-015).
- Location accuracy: ≤ 50 m High, ≤ 500 m Medium, otherwise Low (ADR-016).
- `FormattedAddress` is parsed as a US-style comma address, best effort; the original is
  always kept in `full_address` (ADR-017).
- Fields with no Tive source (`tilt`, `box_open`, `altitude`, cellular operator and
  network type) are `null`.

Expected results for all 13 supplied samples, and why: [docs/TEST_MATRIX.md](docs/TEST_MATRIX.md).

## HTTP API

Send `x-api-key: pxk_…` on the webhook and status endpoints. Full schemas: Swagger.

| Endpoint | Answers |
|---|---|
| `POST /api/webhook/tive` | `202 {"ingest_event_id", "status": "queued"\|"received", "status_url"}`; `400` not a storable JSON object; `401` key; `413` over 64 KiB; `503` database down |
| `GET /api/ingestions/{id}` | `200` status, outcomes, errors, warnings, records, conflicts; `404` unknown or another account's; `401` key; `503` |
| `GET /health` | `200` if Postgres answers, else `503`. No key |

```bash
API=https://paxafe-tive-api.onrender.com   # or http://localhost:8000
curl -s -X POST $API/api/webhook/tive -H "x-api-key: $KEY" -H 'content-type: application/json' \
  --data @payload.json
curl -s $API/api/ingestions/<ingest_event_id> -H "x-api-key: $KEY"
```

Errors are `{"error": {"code", "message"}, "request_id"}`; `request_id` matches the
`X-Request-ID` header and the API's JSON log lines. Keys are never logged, only their
prefix.

## Run it locally

Requirements: Python 3.12 via [uv](https://docs.astral.sh/uv/) (`brew install uv`), Docker
with Compose v2 (on macOS, e.g. [Colima](https://github.com/abiosoft/colima):
`colima start`), and GNU Make.

```bash
make install                    # uv sync --locked; creates .env from .env.example
make up                         # Postgres 16 + ElasticMQ (local SQS), waits until ready
make migrate                    # create the tables (safe to re-run)
make key ACCOUNT=478 NAME=me    # prints a new API key once; only its hash is stored
make api                        # API at http://localhost:8000 (Swagger at /docs)
make worker                     # in a second terminal: worker + sweeper
```

Or run the whole stack (Postgres, ElasticMQ, API, worker) in Docker with
`make pipeline-up`, then `make key …`. `make help` lists every target; `make down` stops
the services and `make reset` also deletes their data.

### Configuration

Settings come from environment variables or `.env` ([.env.example](.env.example)). Invalid
or missing values stop startup with one message listing every problem.

| Variable | Default | |
|---|---|---|
| `DATABASE_URL` | (required) | |
| `SQS_QUEUE_URL` | (required) | |
| `SQS_DLQ_URL` | | only checked by `scripts/check_services.py` |
| `AWS_REGION` | `us-east-1` | |
| `AWS_ENDPOINT_URL` | | local ElasticMQ only |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | | dummy values locally; an IAM user in production |
| `MAX_BODY_BYTES` | `65536` | webhook body limit (`413` above it) |
| `SQS_MAX_RECEIVES` | `5` | must match the queue's redrive policy; a test checks it |
| `DB_TIMEOUT_SECONDS` | `5` | |
| `SQS_TIMEOUT_SECONDS` | `3` | |
| `LOG_LEVEL` | `INFO` | |

Local services bind to `127.0.0.1` only: Postgres on `5433` (databases `paxafe` and
`paxafe_test`), ElasticMQ on `9324` (UI on `9325`). The local credentials are for
development only.

### Run the samples

```bash
uv run python scripts/send_samples.py --base-url http://127.0.0.1:8000
# hosted: --base-url https://paxafe-tive-api.onrender.com --poll-timeout 90
```

It sends all 13 supplied samples under account 478 and sample #10 under 999, then prints
each terminal status. It reads `PAXAFE_API_KEY_478` and `PAXAFE_API_KEY_999`, or prompts
without echoing them. A database that already holds earlier runs answers `duplicate` or
`conflict` instead of `processed`, which is the point.

## Tests

```bash
make check              # ruff lint + format check, then all tests (needs `make up`)
make test-unit          # no services needed
```

| Suite | Covers |
|---|---|
| Transformation (unit) | every field mapping, rounding at each boundary, all 13 samples against expected results written by hand, every output validated against the supplied px schemas, purity |
| Database (integration) | constraints, the status state machine, exact jsonb round trips, migrations |
| API (integration) | auth and account isolation, body limits, malformed JSON, `received` fallback when SQS is down, `503`, logs never contain keys; real responses validated against the OpenAPI schemas |
| Worker (integration) | duplicates and conflicts in every order, retries, fencing, DLQ, sweeper recovery |
| Concurrency (integration) | competing transactions held open on purpose, two real worker processes, a worker killed before commit, two sweepers, tenant isolation |
| End to end | HTTP → SQS → separate worker process → status, then a clean SIGTERM |

Integration tests use their own database (`paxafe_test`) and queues, and refuse to run
against anything that is not local (`tests/integration/safety.py`). Supplied files are
byte-identical copies in `tests/fixtures/supplied/`, checked against `SHA256SUMS`. What
each test expects and why: [docs/TEST_MATRIX.md](docs/TEST_MATRIX.md). GitHub Actions runs
`make check` on every push and pull request.

## Deployment

| Component | Where |
|---|---|
| API | Render web service (Docker), Free plan, Virginia; migrations run as a pre-deploy step |
| Worker + sweeper | Render background worker, Starter, 1 instance |
| Database | Render Postgres 16, private network only (free plan: expires 2027-01-19) |
| Queue | AWS SQS standard queue + DLQ in `us-east-1`, via an IAM user limited to these two queues |
| Mock sender | Vercel |

Definitions are in the repo: `render.yaml` (Render Blueprint) and `deploy/sqs.yaml`
(CloudFormation for the queues and IAM user). Secrets live only in the hosts' environment
settings. Render redeploys `main` after CI passes.

## Performance

Measured on the hosted stack with the mock sender's workload runner (1–100 concurrent
senders, up to 1,000 events per run, fresh devices each run). Full method and data:
[docs/PERFORMANCE.md](docs/PERFORMANCE.md).

- **Webhook acceptance levels off at about 16 requests/s**, with no errors up to 100
  concurrent senders. The limit is the free plan's CPU quota (0.15 CPU): the same image
  locally reached about 100 requests/s at 0.5 CPU (Starter's allocation).
- **One worker processes about 15 events/s** end to end (one thread, one message per
  receive).
- **Under overload the API degrades as designed:** at 100 concurrent senders an
  estimated 90% of responses (from sampled logs) were `202 received` instead of `queued` (the queue hand-off missed its 2 s
  budget for lack of CPU), and every event was still processed within 12 s.
- Not measured: hosted SQS publish latency and Postgres lock statistics, so ruling them
  out as limits is an inference (no enqueue failures; the plateau followed the API's CPU
  cap with Postgres held the same locally), not a measurement. Also not measured: the API
  on Starter on the hosted stack, and two workers on the hosted stack. Two workers were verified correct locally (concurrency tests).

## Guarantees versus future work

**Implemented and tested:** no accepted payload is lost; exact numbers end to end;
earliest-received-wins idempotency in any processing order; per-account isolation enforced
by the key and the schema; independent sensor and location validation; crash, retry, DLQ
and sweeper recovery; fencing against stale workers; safe with more than one worker.

**Not implemented (known trade-offs for this exercise):**

| Area | Today | Next step |
|---|---|---|
| Rate limiting | none per key; only the body-size limit | a per-key token bucket at the edge or in Postgres |
| Key rotation | keys can be created and revoked (`revoked_at`); several keys per account allow overlap | a revoke command, key expiry, audit of last use |
| Long processing | 60 s visibility timeout, no extension; a slower attempt is redelivered and fenced | extend visibility while working if processing ever approaches it |
| Monitoring | JSON logs with request ids and per-stage webhook timings; `/health` | alerts on DLQ depth, `received` backlog, `failed` events and silent devices |
| Database sizing | free Postgres (0.1 CPU, expires 2027-01-19); no retention policy | a paid plan, partitioning `ingest_events` by time, raw-payload retention |
| Worker concurrency | one instance, one message at a time (~15 events/s) | more instances (verified safe), batch receives |
| Ordering | earliest-*received* wins, not earliest *measured* | SQS FIFO per device if strict ordering is ever required |

## Documentation

| Doc | Covers |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, data flow, transactions, state machine, recovery, deployment |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Every decision and assumption with its reasoning (ADR-001 to ADR-032) |
| [docs/TEST_MATRIX.md](docs/TEST_MATRIX.md) | Expected behaviour per sample and edge case; hosted verification |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | Throughput investigation, method and limitations |
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | Each exercise requirement mapped to code, tests and verification |

## Layout

```
app/
  api/          webhook, status and health endpoints; OpenAPI models; request timing
  transform/    pure Tive -> PAXAFE transformation
  worker/       SQS worker and sweeper
  db/           all SQL (repo.py, processing.py), exact jsonb, migration runner
  messaging/    SQS client
  config.py     settings and validation
migrations/     numbered SQL migrations (the schema)
scripts/        migrate, create_api_key, send_samples, check_services, webhook_timings
tests/          unit/, integration/, fixtures/supplied/
deploy/         SQS + IAM CloudFormation;   render.yaml: the Render Blueprint
docs/           architecture, decisions, test matrix, performance
```
