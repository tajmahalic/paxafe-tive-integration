# Architecture: Integration API

Owner of **system design**. Rationale lives in [DECISIONS.md](DECISIONS.md) (ADR-nnn
references below); expected behaviour per input lives in [TEST_MATRIX.md](TEST_MATRIX.md).
The migrations in `migrations/` are the authoritative schema. This document describes
intent and must stay consistent with them.

Status: **implemented and deployed.** The pipeline runs locally (`make check`) and on
Render with AWS SQS (§14).

## 1. System overview

```mermaid
flowchart LR
    T["Tive / Mock Sender"] -->|"POST /api/webhook/tive<br/>x-api-key"| API["Integration API<br/>(FastAPI)"]
    API -->|"1. INSERT raw event<br/>status = received"| DB[("Postgres<br/>system of record")]
    API -->|"2. SendMessage(event id)"| Q[["SQS tive-ingest"]]
    API -->|"3. received → queued<br/>(conditional)"| DB
    Q -->|"long poll"| W["Worker"]
    W -->|"claim, transform, store<br/>one transaction per event"| DB
    Q -.->|"after 5 receives"| DLQ[["SQS tive-ingest-dlq"]]
    S["Sweeper<br/>(inside worker process)"] -->|"re-enqueue stranded events"| Q
    S <-->|"find stranded rows"| DB
    T -->|"GET /api/ingestions/{id}"| API
```

The webhook acknowledges a message as soon as it is durably stored, and processing happens
asynchronously (ADR-001). Postgres is the system of record. SQS carries only event IDs
(a claim check, ADR-002, ADR-005).

## 2. Components

| Component | Responsibility | Does **not** |
|---|---|---|
| **Webhook API** (`app/api/`) | Authenticate, apply light checks (size, JSON object), store the raw event, enqueue its ID, reply `202`. Serve `GET /api/ingestions/{id}` and `GET /health`. | Validate or transform payload contents |
| **Transformer** (`app/transform/`) | Pure function: Tive payload → `TransformResult` (normalized sensor, normalized location, per-part errors, warnings). Deterministic. | Touch DB, SQS, HTTP, auth, or earlier messages |
| **Worker** (`app/worker/`) | Long-poll SQS, claim the event, check the account, run the transformer, apply duplicate/conflict rules, write results and status in one transaction, then delete the message. | Decide mapping rules (that's the transformer) |
| **Sweeper** (`app/worker/sweeper.py`) | Periodically re-enqueue events stranded in `received` / `queued` / `processing`; mark events `failed` when attempts are exhausted. | Process payloads itself |
| **Repository** (`app/db/`) | All SQL. Conditional state transitions, natural-key upserts, locking. | Business rules beyond SQL |
| **Messaging** (`app/messaging/`) | Thin boto3 wrapper: `enqueue`, `receive`, `ack`. Named `messaging` so it doesn't shadow the stdlib `queue` module. | Retry policy (that's SQS redrive + sweeper) |

### Transformer modules (`app/transform/`)

`transform(payload) -> TransformResult` in `tive.py` runs three steps: the payload must be
an object; it is validated as a `TivePayload`; then `sensor.py` and `location.py` map it to
the output records. Two sets of pydantic models sit at the two edges (ADR-028):

- **Input, `payload.py`:** `TivePayload` and its nested sections (`LocationIn`,
  `TemperatureIn`, ...) use Tive's own field names. Each field declares its policy:
  identity fields fail validation (the message is rejected); `part(...)` sections
  (Temperature, Location) record errors that invalidate only their part; `Opt*` and `Section`
  fields become `None` with a warning (ADR-026). Errors and warnings are collected in a
  `ReadContext` passed to `model_validate`. Values are kept exactly as sent (exact
  Decimals); bounds are pydantic `Field(ge=, le=)` constraints checked on that exact value.
  Only epoch seconds (to ms) and numeric strings are normalized while reading.
- **Output, `models.py`:** `SensorRecord` and `LocationRecord` are strict, frozen pydantic
  models that mirror the px schemas.

`sensor.py` and `location.py` map one to the other and round to the PAXAFE precision
(half away from zero, ADR-014); each starts with its field table. `rules.py` holds every constant and assumption; `rounding.py`,
`address.py` and `jsonio.py` (exact-decimal parsing) are small helpers; `result.py`
defines `TransformResult`.

## 3. End-to-end data flow

1. The sender POSTs a Tive JSON payload with `x-api-key`.
2. The API resolves the key to an account (ADR-019), checks size and that the body is a
   JSON object, and inserts `ingest_events` with `status='received'`, the raw `payload`,
   `payload_sha256` and a monotonically increasing `receive_seq`.
3. The API sends `{"ingest_event_id": "<uuid>"}` to SQS and then runs
   `received → queued` *only if the row is still `received`*. It replies `202`.
4. The worker receives the message, claims the event, and transforms the stored payload.
5. In one transaction it upserts the sensor and/or location reading by natural key,
   resolves duplicates and conflicts, records conflicts, updates displaced events, and
   sets the final status, outcomes, errors and warnings.
6. After commit, the worker deletes the SQS message.
7. The sender polls `GET /api/ingestions/{id}` for the outcome.

## 4. Webhook request lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant S as Sender
    participant A as API
    participant P as Postgres
    participant Q as SQS
    S->>A: POST /api/webhook/tive (x-api-key, JSON)
    A->>P: SELECT active key by sha256(key)
    alt missing / unknown / revoked key
        A-->>S: 401
    end
    alt body > MAX_BODY_BYTES
        A-->>S: 413
    end
    alt not JSON / not an object
        A-->>S: 400
    end
    A->>P: INSERT ingest_events (status=received) [T1, commit]
    alt DB unavailable
        A-->>S: 503 (sender should retry)
    end
    A->>Q: SendMessage(ingest_event_id)
    alt SQS send ok
        A->>P: UPDATE … SET status=queued WHERE id=$1 AND status='received' [T2]
    else SQS send fails
        Note over A,P: row stays 'received'; the sweeper enqueues it later
    end
    A-->>S: 202 {ingest_event_id, status_url}
```

| Case | Response | Stored |
|---|---|---|
| Missing, unknown or revoked key | `401` | no |
| Body over `MAX_BODY_BYTES` (64 KiB) | `413` | no |
| Invalid JSON or not an object | `400` | no |
| JSON Postgres can't store (NUL / unpaired surrogate in text, number outside `numeric`, nesting > 64) | `400` | no |
| DB unavailable | `503` | no |
| SQS unavailable | `202` | yes (`received`) |
| Accepted | `202` | yes (`queued`; still `queued` in the body if a worker claimed it before T2) |

The webhook does **not** validate payload contents (ADR-020). Content problems are
reported through the ingestion status, which keeps the webhook fast and means a
validation bug can never cause data loss.

### Status endpoint response (ADR-030, adopted in Phase 3 with the changes in ADR-031)

`GET /api/ingestions/{id}` with the event's account key. `404` for unknown ids and for
another account's ids. The 202 body is `{"ingest_event_id", "status", "status_url"}`, with
`status` `queued` or `received` and `status_url` a path relative to the API base URL.

```json
{
  "ingest_event_id": "uuid",
  "status": "received | queued | processing | processed | partial | duplicate | conflict | rejected | failed",
  "received_at": "ISO-8601",
  "status_changed_at": "ISO-8601",
  "attempts": 1,
  "outcomes": {"sensor": "stored | duplicate | conflict | invalid", "location": "..."},
  "errors": {"identity": [Issue], "sensor": [Issue], "location": [Issue], "processing": [{"code", "message"}]},
  "warnings": [Issue],
  "sensor": "px sensor record or null",
  "location": "px location record or null",
  "metadata": {"probe_temperature": "9.94", "shipment_id": "...", "public_shipment_id": "..."},
  "conflicts": [{"part", "kept_ingest_event_id", "losing_ingest_event_id", "differences", "detected_at"}]
}
```

`Issue` is `{"code", "field", "message", "raw"}` (the transformer's `Issue`). `outcomes` is
`null` for events rejected before their parts were evaluated. `sensor` / `location` are
exactly the px records, so they validate against the px schemas; our own columns go in
`metadata`. The sender only requires `status`. A pending event (`received`, `queued`,
`processing`) has `outcomes: null`, empty error groups and warnings, `sensor`/`location`
null, null `metadata` values and `conflicts: []`. Error bodies (4xx/503) are
`{"error": {"code", "message"}, "request_id"}`. Code: `app/api/` (`webhook.py`, `status.py`,
`main.py`). Every body is documented by a Pydantic model in `app/api/models.py` (ADR-032);
`sensor` and `location` are the transformer's `SensorRecord` / `LocationRecord`. The
OpenAPI document (`/openapi.json`, Swagger at `/docs`) is generated from those models;
the bodies themselves are still built as dicts and written with `exact_dumps`.

## 5. Authentication and account isolation

- Keys look like `pxk_<random>`, with 32 random bytes. Only `sha256(key)` is stored, and
  lookup is by hash. Keys are high-entropy, so a fast hash is appropriate; password
  hashing (bcrypt/argon2) isn't needed (ADR-019).
- **The account always comes from the key, never from the payload.** The worker compares
  the payload's `AccountId`:
  - absent → the key's account is used (samples #2, #5, #9, #11, #13 have none);
  - present and different → `rejected` (`account_mismatch`). The transformer is not
    involved; this is an ingestion rule (ADR-018).
- `account_id` is a required column on every table and the first column of each natural
  key and natural-key lookup index. Composite foreign keys on `(account_id, id)` stop a
  reading or conflict from referencing another account's event. Unique keys on globally
  unique values (surrogate ids, `key_hash`, `receive_seq`) and the sweeper's status indexes
  are not tenant-prefixed. `GET /api/ingestions/{id}` returns `404` for another account's event, so other
  accounts' IDs aren't revealed.
- Never log API keys. Log `key_prefix` only.

## 6. Database responsibilities

Authoritative DDL: `migrations/001_init.sql`, applied by `make migrate`. It started from the
original schema draft, **with these changes** (column sizes,
account-isolation foreign keys and the status trigger are in ADR-029):

| Change | Why |
|---|---|
| `ingest_events.receive_seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE` | Total, tie-free order for "earliest received" (ADR-009) |
| `ingest_events.status_changed_at timestamptz` | Sweeper detects stranded events using `received_at`, `enqueued_at`, or `processing_started_at`, according to state |
| `failed` is not terminal: an operator redrive can reclaim it | DLQ redrive must be able to reprocess |
| Part outcomes: `stored`, `duplicate`, `conflict`, `invalid`; NULL = not evaluated (dropped `absent`) | Tive requires both `Temperature` and `Location`; `absent` had no real case |
| Readings carry `source_ingest_event_id` and `source_receive_seq` | The reading always records which event it came from: the earliest-received one (§10) |
| `ingest_events` gets `device_imei`, `timestamp_ms` (set at processing) + index `(account_id, provider, device_imei, timestamp_ms)` | Find every event that shares a natural key, to reconcile their outcomes (§10) |
| `ingest_events` gets `sensor_data`, `location_data` jsonb: the event's own normalized part, NULL if invalid | Each event's outcome is recomputed by comparing *its* data to the stored reading; also shown by the status endpoint |
| No `next_attempt_at` / `locked_at` columns | They belonged to an earlier Postgres-queue design; SQS replaces them |

Tables: `accounts`, `api_keys`, `ingest_events` (raw payload, status, outcomes, errors,
warnings, attempts), `sensor_readings`, `location_readings`, `reading_conflicts`.
`numeric(19,s)` columns store spec-rounded values exactly (ADR-014), sized so every value
the transformer accepts fits; coordinates are exact `numeric`. CHECK constraints duplicate
the PAXAFE enums and ranges, so a transformer bug cannot persist an invalid row.
Composite foreign keys keep an event, its key, its readings and its conflicts in one
account. A trigger refuses any status change that is not in the §9 diagram and keeps
`status_changed_at` (ADR-029). `app/db/repo.py` holds the SQL for keys and the T1, T2, T3
and T5 transitions; each is a conditional UPDATE with its allowed sources as constants.

## 7. Queue and worker

| SQS setting | Value | Reason |
|---|---|---|
| Queue type | Standard | Throughput; ordering is handled by device timestamp + natural key |
| Visibility timeout | 60 s | Far above processing time (milliseconds); limits redelivery latency |
| `maxReceiveCount` (redrive) | 5 | Matches the `SQS_MAX_RECEIVES` setting; a test asserts they agree |
| Long polling | 20 s `WaitTimeSeconds` | Fewer empty receives |
| Message body | `{"ingest_event_id": "<uuid>"}` | Claim check: the payload lives only in Postgres |

Worker loop: receive up to 10 messages → handle each (§8) → delete after commit.
On SIGTERM it finishes the current message and stops polling.

## 8. Transaction boundaries

| ID | Where | Statement(s) | Commit |
|---|---|---|---|
| T1 | Webhook | `INSERT ingest_events (status='received')` | before calling SQS |
| T2 | Webhook / sweeper | `UPDATE … SET status='queued', enqueued_at=now() WHERE id=$1 AND status='received'` (the trigger sets `status_changed_at`) | immediately |
| T3 | Worker claim | `UPDATE … SET status='processing', attempts=attempts+1, processing_started_at=now() WHERE id=$1 AND status IN ('received','queued','processing','failed') RETURNING …, attempts` | immediately (so attempts count even if T4 rolls back). **Not exclusive:** a redelivery re-claims a `processing` row, so two workers can hold one event; the returned `attempts` is the fencing token |
| T4 | Worker process | `BEGIN; SELECT … FOR UPDATE` own event → if terminal, stop. Account check → save own normalized parts → lock/upsert sensor reading → lock/upsert location reading → reconcile outcomes of every event sharing those keys (§10) → log conflicts → set statuses. `COMMIT` | one transaction |
| T5 | Worker failure | `UPDATE … SET status='failed', errors=errors\|\|… WHERE id=$1 AND status='processing' AND attempts=$2` on the last allowed receive; `$2` is this worker's attempt, so a stale worker can't fail a newer attempt | immediately |

The transformer runs **before** T4 opens. It is pure, so the transaction stays short.

**Lock order inside T4** (deadlock avoidance): own event row → sensor reading (natural
key) → location reading → other events sharing the key, in `receive_seq` order. Only
events whose processing has *committed* are reconciled (their outcomes are non-NULL in
the committed row version), so an event still mid-processing is never selected or waited
on. A committed event can only be held briefly by a terminal-check transaction, which
never waits on reading rows. Postgres detects any
remaining deadlock and aborts one transaction. That transaction raises, the SQS message
is not deleted, and it is retried.

## 9. State machine

```mermaid
stateDiagram-v2
    [*] --> received: T1 webhook insert
    received --> queued: T2 enqueue confirmed (webhook or sweeper)
    received --> processing: T3 worker got the SQS message before T2 ran
    queued --> processing: T3 claim
    processing --> processing: T3 redelivery (attempts+1)
    processing --> processed: T4
    processing --> partial: T4
    processing --> duplicate: T4
    processing --> conflict: T4
    processing --> rejected: T4
    processing --> failed: T5 last receive / sweeper attempts exhausted
    queued --> queued: sweeper re-enqueue (stranded)
    processing --> queued: sweeper re-enqueue (stranded)
    failed --> processing: T3 after operator DLQ redrive
    processed --> duplicate: reconciled (§10)
    processed --> conflict: reconciled (§10)
    duplicate --> processed: reconciled (§10)
    duplicate --> conflict: reconciled (§10)
    conflict --> processed: reconciled (§10)
    conflict --> duplicate: reconciled (§10)
```

(`partial` events take part in reconciliation the same way through their valid part; the
diagram omits those edges for readability.)

**Terminal states:** `processed`, `partial`, `duplicate`, `conflict`, `rejected`. An event's
own processing never runs twice. The single exception is *reconciliation*: when another
event with the same natural key is processed, the outcomes of all events sharing that key
are recomputed (§10), so a terminal event can move between `processed`, `partial`,
`duplicate` and `conflict`. `rejected` and `failed` events have no valid parts and are never
reconciled. `status_changed_at` and `reading_conflicts` record when and why.

**Every transition is a conditional `UPDATE … WHERE status IN (…)`.** It changes nothing if
another actor has already moved the row on. This is how a slow webhook T2 can never
overwrite a worker's result.

**Overall status from part outcomes** (first match wins):

1. Identity error or account mismatch → `rejected` (outcomes NULL)
2. No part `stored`/`duplicate`/`conflict` (every part `invalid`) → `rejected`
3. Any part `conflict` → `conflict`
4. Any part `invalid` → `partial`
5. Every part `duplicate` → `duplicate`
6. Otherwise → `processed`

## 10. Duplicates and conflicts

**Natural key:** `(account_id, provider, device_imei, timestamp_ms)`, for sensor and
location separately (ADR-008).

**Identical** means every stored *data* column of that part is equal after normalization
and rounding (ADR-008):

- sensor: the PAXAFE sensor fields plus `probe_temperature`;
- location: the PAXAFE location fields (including the parsed address parts) plus
  `shipment_id` and `public_shipment_id`.

The comparison ignores metadata (IDs, `created_at`, source event), warnings, and raw-payload
differences that don't change a stored value: Fahrenheit, key order, `EntityName`,
float noise below the rounding precision, and missing vs `null` optional fields.

**Earliest received** means the lowest `ingest_events.receive_seq`. It is assigned by a
Postgres identity column at T1, so it is unique (no ties), deterministic, and follows
arrival order closely. It does not depend on the order workers process events, and
`received_at` is informational only (ADR-009).

**Rule: the result for a natural key depends only on the set of events processed, not
the order they were processed in.** For each part (sensor, location) and natural key:

| Term | Definition |
|---|---|
| winner | the processed event with the lowest `receive_seq` whose part is valid |
| stored reading | the winner's normalized data; `source_ingest_event_id`/`source_receive_seq` = the winner |
| outcome `stored` | this event is the winner |
| outcome `duplicate` | not the winner; data identical to the stored reading |
| outcome `conflict` | not the winner; data differs from the stored reading |
| outcome `invalid` | the part failed validation and takes no part in the comparison |

Per part, inside T4 (after locking own event row):

```
1. Save this event's normalized part (sensor_data / location_data) and key columns.
2. INSERT reading … ON CONFLICT ON CONSTRAINT <natural_key> DO NOTHING
   if not inserted: SELECT the reading FOR UPDATE
     if incoming.receive_seq < reading.source_receive_seq:
         overwrite data AND source with the incoming event      (identical or not)
3. Reconcile: SELECT every committed event with this key and a valid part
   (plus this one) FOR UPDATE, in receive_seq order; set each outcome by the table above;
   recompute each changed event's overall status (§9); append a reading_conflicts row for
   each (winner, conflicting event) pair not already logged.
```

Step 2 always overwrites the source when an earlier-received event arrives, even if its
data is identical. That fixes a flaw found in review: with receive order 1=A, 2=B, 3=A
and processing order 3, 1, 2, the earlier design treated event 1 as a plain duplicate
without taking over the source, so event 2 (seq 2 < seq 3) then replaced A with B.
Under this rule, event 1 becomes the source, event 2 is a `conflict`, event 3 a
`duplicate`, and the stored value is A in all six processing orders (TEST_MATRIX L2).

Step 3 replaces the earlier "known limitation": outcomes are relabelled whenever the
winner changes, so `stored`/`duplicate`/`conflict` always describe the current stored
reading. The number of events sharing one key is tiny (normally 1–3), so reconciling
all of them costs little.

Concurrency: two events with the same key serialize on the reading's unique index or row
lock, so reconciliation for a key never runs twice at once. `reading_conflicts` is an
append-only audit log, so the history survives later changes of winner. The *current*
outcome is always on the event.

A brute-force model of this rule (every assignment of 3 values to 4 events, all 24
processing orders) gave order-independent final readings and outcomes. Phase 4 must prove
the same against real Postgres.

## 11. Failure recovery, retries and the dead-letter queue

| Failure | What happens | Ends as |
|---|---|---|
| SQS down at the webhook | Row stays `received`; `202` returned | Sweeper enqueues it after `UNQUEUED_AFTER` (2 min) |
| Webhook crashes after T1, before send | Same as above | Same |
| Worker gets the message before the webhook's T2 | T3 allows `received → processing`; the late T2 matches no row | Normal processing |
| Worker crashes mid-T4 | Transaction rolls back; message not deleted; redelivered after 60 s | Normal processing on redelivery |
| Two workers hold the same message (visibility expired) | Both may run T3; T4 locks the event row; the second sees a terminal status and stops | One set of side effects |
| Commit succeeds, `DeleteMessage` fails | Redelivered; T3 matches nothing (terminal) | Message acked, no-op |
| Repeated enqueue (webhook + sweeper) | Extra SQS messages are no-ops for the same reason | Same |
| Database down during processing | T4 fails; message redelivered; T5 on the 5th receive if the DB is back | `failed` + DLQ, or processed later |
| Poison message (deterministic crash) | 5 receives → T5 marks `failed` → SQS moves it to the DLQ | `failed`; operator inspects, fixes, redrives |
| Worker dies on the last receive before T5 | Message moves to the DLQ; row stranded in `processing` | Sweeper: if `attempts < MAX_PROCESSING_ATTEMPTS` (10), re-enqueue; else mark `failed` |
| Row stranded in `queued` (by `enqueued_at`, refreshed after each confirmed resend) or `processing` (by `processing_started_at`) for `STRANDED_AFTER` (15 min) | Sweeper re-enqueues it (bounded by attempts) | Processed, or `failed` |

Bad data is **not** a failure: it ends `rejected` or `partial` on the first attempt and is
never retried. Only unexpected exceptions are retried.

The status endpoint uses one SQL statement so event outcomes and conflicts share a snapshot.

The sweeper selects candidates with `FOR UPDATE SKIP LOCKED LIMIT n`, so several worker
instances can run it safely. Even a double send is harmless (idempotent processing).

## 12. Observability

- JSON logs carrying `request_id` (API) or `ingest_event_id` and `sqs_message_id` (worker).
  Keys are never logged.
- `GET /health`: database connectivity (fails the check) and SQS reachability (reported,
  doesn't fail the check, because the webhook keeps working without SQS).
- Ops signals: DLQ depth, counts of events by status, age of the oldest `received`/`queued`
  event. Alerts for dropped messages, off-cadence devices and nonsensical values were
  raised in the interview and are deferred.

## 13. Local development

```mermaid
flowchart LR
    Dev["Host: uv run (API, worker, pytest)"] -->|"localhost:5433"| PG[("postgres:16<br/>DBs: paxafe, paxafe_test")]
    Dev -->|"localhost:9324"| EMQ[["ElasticMQ<br/>tive-ingest(+dlq)<br/>tive-ingest-test(+dlq)"]]
```

- `docker compose` (Colima on macOS) runs Postgres 16 and ElasticMQ. The app runs on the
  host with `uv`; app containers arrive with the Dockerfile in Phase 3/4.
- Integration tests use their **own** database (`paxafe_test`) and queues
  (`tive-ingest-test`, `tive-ingest-test-dlq`), so tests never touch dev data.
- Queue configuration lives in `docker/elasticmq.conf` and mirrors production settings.
  A test checks that the redrive limit equals `SQS_MAX_RECEIVES`.

## 14. Deployment

```mermaid
flowchart LR
    Sender["Mock Sender<br/>(Vercel)"] -->|HTTPS + key held server-side| Web["Render web service<br/>FastAPI"]
    Web --> RPG[("Render Postgres")]
    Web --> SQS[["AWS SQS + DLQ"]]
    SQS --> Wk["Render background worker<br/>worker + sweeper"]
    Wk --> RPG
```

- AWS is used only for SQS, through an IAM user restricted to Send/Receive/Delete/
  GetQueueAttributes on the two queues (ADR-021).
- Migrations run as a pre-deploy step. Secrets are kept in Render environment variables.
- Live: API `https://paxafe-tive-api.onrender.com` (Render web service, Docker, Free
  plan, Virginia; it sleeps after 15 idle minutes), worker as a Render background worker, private Render Postgres 16
  (free plan, expires 2027-01-19), and SQS `paxafe-tive-ingest` + DLQ in `us-east-1`
  (60 s visibility, DLQ after 5 receives). Definitions: `render.yaml`, `deploy/sqs.yaml`.
- Verified on the hosted stack: TEST_MATRIX "Hosted verification".
