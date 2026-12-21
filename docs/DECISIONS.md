# Architecture Decision Records

Owner of **rationale**. Design details live in [ARCHITECTURE.md](ARCHITECTURE.md), and
expected behaviour in [TEST_MATRIX.md](TEST_MATRIX.md).

Each ADR says where its premise comes from:

- **Requirement**: stated in `EXERCISE.md` or the supplied schemas.
- **Decision**: our choice where the exercise leaves it open.
- **Assumption**: inferred behaviour the supplied materials don't establish. Every
  assumption should appear in the submission's assumptions list.

Status values: `Accepted`, `Proposed` (not yet needed), `Superseded by ADR-nnn`.

## Index

| ADR | Title | Basis | Status |
|---|---|---|---|
| 001 | Asynchronous ingestion | Decision | Accepted |
| 002 | SQS as the work queue | Decision | Accepted |
| 003 | PostgreSQL as system of record | Requirement + Decision | Accepted |
| 004 | Preserve every raw payload | Decision | Accepted |
| 005 | DB-first write, claim-check message, sweeper recovery | Decision | Accepted |
| 006 | Conditional state transitions | Decision | Accepted |
| 007 | Idempotent processing | Decision | Accepted |
| 008 | Natural key and duplicate equality | Decision | Accepted |
| 009 | Earliest-received conflict resolution | Decision | Accepted |
| 010 | Partial acceptance | Decision | Accepted |
| 011 | Pure transformation layer | Decision | Accepted |
| 012 | Timestamp normalization | Requirement + Assumption | Accepted |
| 013 | Numeric string coercion | Assumption | Accepted |
| 014 | Decimal half-up rounding and exact storage | Requirement + Assumption | Accepted |
| 015 | Probe fault codes | Assumption | Accepted |
| 016 | Location accuracy categories | Assumption | Accepted |
| 017 | Address parsing | Assumption | Accepted |
| 018 | Account isolation | Requirement + Decision | Accepted |
| 019 | API key authentication | Requirement + Decision | Accepted |
| 020 | Light validation at the webhook | Decision | Accepted |
| 021 | Deployment: Render + AWS SQS | Decision | Accepted (deployed) |
| 022 | Mock sender credential strategy | Decision | Accepted (Phase 6) |
| 023 | Two independent repositories | Requirement + Decision | Accepted |
| 024 | Plain SQL with psycopg; SQL migrations | Decision | Accepted |
| 025 | Field-mapping choices the schemas leave open | Requirement + Assumption | Accepted |
| 026 | Optional-field violations null the field, not the part | Decision | Accepted |
| 027 | Transformer validation details (Phase 1) | Decision + Assumption | Accepted |
| 028 | Pydantic models for the Tive input and PAXAFE output | Decision | Accepted |
| 029 | Database schema details (Phase 2) | Decision + Assumption | Accepted |
| 030 | Mock sender stack and status response contract | Decision | Accepted (stack); contract adopted in Phase 3 with the changes in ADR-031 |
| 031 | HTTP API details (Phase 3) | Decision + Assumption | Accepted |
| 032 | Pydantic response models for OpenAPI; responses built as before | Decision | Accepted |

---

## ADR-001: Asynchronous ingestion

- **Context.** The exercise leaves sync vs async open and asks how we think about scale.
  Webhook senders typically time out quickly and retry on errors.
- **Decision.** The webhook stores the raw event, enqueues its ID, and replies `202`.
  Validation, transformation and storage happen in a worker.
- **Alternatives.** Synchronous processing. It's simpler and the sender sees the result
  immediately, but a slow database or a bug in the transformer becomes a sender-visible
  failure, and throughput is tied to request latency.
- **Rationale.** The sender's acknowledgement depends only on a durable write. Processing
  capacity scales independently, and a processing bug never causes the sender to lose data.
- **Consequences.** Results come from `GET /api/ingestions/{id}`, not the webhook response.
  We need a queue, a worker and recovery for the gap between the two writes (ADR-005).
- **Assumption.** Tive retries on 5xx and timeouts. The design is safe whether or not it
  does: data is stored before the `202`, and processing is idempotent.

## ADR-002: SQS as the work queue

- **Context.** Async needs a queue. Options considered: a Postgres table with
  `FOR UPDATE SKIP LOCKED`, Redis/BullMQ, SQS.
- **Decision.** AWS SQS standard queue with a dead-letter queue (`maxReceiveCount` 5),
  and ElasticMQ locally.
- **Alternatives.** A Postgres queue: one fewer system and no write gap, but hand-written
  claim, stale-lock and retry logic, and it shares load with the system of record.
  Redis: another stateful service to run, with weaker durability defaults.
- **Rationale.** Managed, proven crash recovery (visibility timeout), retry limits and
  dead-lettering, and horizontal worker scaling. It also matches the design proposed in
  the first-round interview (endpoint → SQS → workers → Postgres).
- **Consequences.** Delivery is at least once and unordered, so processing must be
  idempotent (ADR-007) and order-independent (ADR-009). There are two writes per event
  (ADR-005). AWS credentials and a local emulator are needed.

## ADR-003: PostgreSQL as system of record

- **Context.** The exercise requires a database, running both locally and deployed.
- **Decision.** PostgreSQL 16.
- **Rationale.** Transactions spanning raw events, readings and conflicts; row locks;
  unique constraints for idempotency; CHECK constraints for the PAXAFE enums and ranges;
  `jsonb` for raw payloads; exact `numeric`. Also mentioned in the interview as PAXAFE's store.
- **Consequences.** Concurrency correctness is enforced by the database rather than by
  application code.

## ADR-004: Preserve every raw payload

- **Decision.** Every authenticated message is inserted into `ingest_events.payload`
  before anything else, including duplicates, conflicts and rejected messages. Nothing is
  deleted.
- **Rationale.** Audit (pharma compliance, and raised in the interview), reprocessing after
  a transformer fix, and dispute resolution with the provider.
- **Consequences.** Storage grows with traffic. Partitioning and retention are deferred
  improvements.

## ADR-005: DB-first write, claim-check message, sweeper recovery

- **Context.** Writing to Postgres and SQS can't be atomic. Either order can leave a gap.
- **Decision.** (1) Commit the raw row (`received`). (2) Send only the event ID to SQS.
  (3) Conditionally mark it `queued`. If step 2 fails or the process dies, the row stays
  `received` and the **sweeper** enqueues it after 2 minutes. The sweeper also
  re-enqueues events stranded in `queued`/`processing` for 15 minutes, bounded by
  `MAX_PROCESSING_ATTEMPTS` (10), after which the event is marked `failed`.
- **Alternatives.** SQS first: the gap becomes "queued but not stored", which loses
  data. A full transactional outbox with a separate relay: more machinery for the same
  guarantee at this scale. Replying `503` when SQS is down: the sender would resend data
  we already hold.
- **Rationale.** Postgres is the only place an event can't be lost. Recovery is periodic,
  bounded and idempotent.
- **Consequences.** Recovery latency is minutes, not seconds, when SQS is down. A
  sweeper re-enqueue can create a redundant message; that's harmless (ADR-007).

## ADR-006: Conditional state transitions

- **Context.** The webhook, the sweeper and several workers can act on the same event
  concurrently. For example, a worker can finish before the webhook's `received → queued`
  update runs.
- **Decision.** Every status change is `UPDATE … WHERE id=$1 AND status IN (<allowed
  sources>)`. The allowed transitions are listed in ARCHITECTURE §9. A transition that
  matches no row is a no-op, not an error.
- **Rationale.** A stale actor can never overwrite newer state. No application-level locks.
- **Consequences.** Every repository method that changes status has an explicit
  allowed-source set, and tests cover the race orderings.

## ADR-007: Idempotent processing

- **Decision.** T4 starts by locking the event row (`SELECT … FOR UPDATE`). If the event
  is already terminal, the transaction ends with no side effects, and the message is acked.
  Reading writes go through natural-key upserts (ADR-008).
- **Rationale.** SQS redelivery, visibility expiry, repeated enqueues and
  commit-then-ack failure all reduce to "process at most once per event".
- **Consequences.** Concurrent deliveries of the same event serialize on one row lock.

## ADR-008: Natural key and duplicate equality

- **Decision.** A reading's identity is `(account_id, provider, device_imei,
  timestamp_ms)`, separately for sensor and location. Two readings are **identical** when
  every stored data column of that part is equal after normalization and rounding:
  - sensor: PAXAFE sensor fields + `probe_temperature`;
  - location: PAXAFE location fields (including the parsed address) + `shipment_id`,
    `public_shipment_id`.
- **Excluded from the comparison:** metadata (IDs, timestamps of storage, source event),
  warnings, and raw differences that don't change a stored value (Fahrenheit, key order,
  `EntityName`, sub-precision float noise, missing vs `null`).
- **Rationale.** We compare what consumers see. Raw differences stay auditable in
  `ingest_events`. A different probe value is a real data difference because we store it.
- **Outcome definitions** (per part, relative to the current stored reading, ADR-009):
  `stored` = this event is the reading's source; `duplicate` = identical data, not the
  source; `conflict` = different data; `invalid` = part failed validation.
- **Consequences.** A resend that only changes Fahrenheit is a `duplicate`. A resend with
  a different probe temperature is a `conflict`.

## ADR-009: Earliest-received conflict resolution

*Revised after an independent Phase 0 review: identical earlier events take over the source, and
outcomes of all events sharing a key are reconciled.*

- **Context.** Samples #1, #2 and #9 share a natural key with different data. A
  "first written wins" rule would depend on SQS delivery order, which isn't guaranteed.
- **Decision.** The reading from the event with the **lowest `receive_seq`** wins.
  `receive_seq` is a Postgres identity column assigned at the webhook insert: unique, so
  there are no ties, and it follows arrival order closely.
  - When an event with a lower `receive_seq` than the reading's source is processed, it
    becomes the source and its data is written, **whether or not the data is identical**.
  - After every change to a key, the outcomes of all processed events sharing that key are
    recomputed from the definitions in ADR-008, and their statuses updated. Clashes are
    appended to `reading_conflicts`.
  - Invariant: the stored reading and every event's outcome are a function of the *set*
    of processed events, not the order they were processed in.
- **Alternatives.** First written wins (order-dependent). Latest wins (a stale retry can
  overwrite good data). `received_at` with a UUID tie-break (timestamps collide; UUID
  order is arbitrary). Picking the "most complete" message (subjective, hard to defend).
- **Rationale.** A deterministic outcome for a given arrival order, independent of worker
  scheduling. It also preserves the reading that reached us first, which is most likely
  the original.
- **Why the revision.** The first version only replaced the reading when an earlier event
  had *different* data. With receive order 1=A, 2=B, 3=A processed as 3, 1, 2, event 1
  was treated as a duplicate of 3 without taking over the source, so event 2 (seq 2 < 3)
  then replaced A with B. It also left earlier `duplicate`/`stored` labels stale after a
  displacement (previously documented as a "known limitation", now removed).
- **Alternatives to the revision.** Moving the source but never relabelling other events
  (smaller, but outcomes would still depend on processing order). Recomputing outcomes on
  read (no stored outcome; complicates the status endpoint and history).
- **Consequences.**
  - A reading can be replaced after it was first stored. Readers must tolerate in-place
    updates (`updated_at` changes).
  - A terminal event's status can change later (e.g. `processed` → `duplicate`) when an
    earlier-received event with the same key is processed afterwards. The status endpoint
    always shows the current outcome; `status_changed_at` and `reading_conflicts` show the
    history.
  - Each event stores its own normalized part data (`sensor_data`, `location_data`) and key
    columns so it can be compared again later.
  - Lock order is defined in ARCHITECTURE §8.
- **Assumption.** That the earliest-received message is the authoritative one is a policy
  choice; Tive's documentation (not supplied) might say otherwise.

## ADR-010: Partial acceptance

- **Decision.** Identity fields (`DeviceId`, `DeviceName`, `EntryTimeEpoch`) and the
  account check are shared: if either fails, the whole message is rejected. Beyond that,
  sensor and location are validated independently, and whichever passes is stored. Status
  is `partial` with the reason for the other part.
- **Rationale.** A GPS glitch (sample #2, latitude 95) shouldn't discard proof that the
  product stayed cold.
- **Consequences.** One message can produce one reading or two.

## ADR-011: Pure transformation layer

- **Decision.** `app/transform` is a pure function from a payload to a `TransformResult`.
  It knows nothing about auth, accounts, the database, SQS, or earlier messages.
- **Rationale.** Correctness of the mapping (35% of the grade) can be tested exhaustively
  and quickly. Ingestion concerns such as duplicates, conflicts and account mismatch are
  tested separately against real Postgres.
- **Consequences.** Sample #2 transforms to "sensor valid, location invalid", while its
  ingestion status after #1 is `conflict`. Sample #10 transforms cleanly and is rejected
  only at ingestion under the wrong account. TEST_MATRIX keeps the two levels apart.

## ADR-012: Timestamp normalization

- **Requirement.** `timestamp` comes from `EntryTimeEpoch`, in epoch milliseconds.
- **Decision.** An integer `EntryTimeEpoch` below 100,000,000,000 is treated as **seconds**
  and multiplied by 1000, with a warning (sample #6). Booleans and non-integers are
  rejected. When `EntryTimeUtc` is present and differs from the epoch by more than
  1 second, **the epoch wins** and a warning records the difference.
- **Assumption.** Sample #12's `EntryTimeUtc` is exactly 5 hours behind its epoch. We
  *suspect* US Eastern local time labelled as `Z` (the shipment is in Charlotte, NC, in
  February). This is a hypothesis; the code doesn't depend on it, and the warning
  reports the raw difference only.
- **Rationale.** The epoch is the documented source field, and it's a number, not a
  formatted string.

## ADR-013: Numeric string coercion

- **Assumption.** A JSON string containing a clean decimal number (`"10.5"`, `"-100"`)
  in a numeric field is a formatting defect, not a different value (sample #8).
- **Decision.** Convert it and add a warning. Anything else (`"10.5C"`, `"N/A"`, `""`)
  is a field error. It invalidates the part for core fields (temperature, latitude,
  longitude) and nulls the field for optional ones (ADR-026).
- **Rationale.** Rejecting would lose a valid cold-chain reading over quotation marks.
  The warning makes a provider-side change visible.

## ADR-014: Decimal half-up rounding and exact storage

- **Requirement.** Decimal places per field come from the PAXAFE schemas.
- **Assumption.** Rounding is half away from zero: the PAXAFE example rounds `-0.5625` to
  `-0.563` and `-0.4375` to `-0.438`. Python's `round()` uses banker's rounding on binary
  floats and gives `-0.562`.
- **Decision.** Round with `Decimal(str(value)).quantize(…, ROUND_HALF_UP)`. Preserve
  the JSON text value where possible (parse with `parse_float=Decimal`) and store in
  `numeric(p,s)` columns.
- **Consequences.** Tests pin the half-way cases, including `2.675 → 2.68` (which fails
  with naive float handling).

## ADR-015: Probe fault codes

- **Assumption.** `ProbeTemperature.Celsius` values `327.67` (0x7FFF / 100) and `-32768`
  (int16 minimum) are sensor fault codes meaning "no reading", not real temperatures
  (samples #4, #7). They match common embedded "no value" values, but nothing supplied
  confirms this.
- **Decision.** Store `probe_temperature` as `NULL`, with a warning that keeps the raw value.
- **Consequences.** The main `Temperature` reading is unaffected. The fault-code list is
  one constant, easy to extend.

## ADR-016: Location accuracy categories

- **Assumption.** The PAXAFE schema defines `High`/`Medium`/`Low` without thresholds.
- **Decision.** ≤50 m High, ≤500 m Medium, >500 m Low, `NULL` if accuracy is missing.
  The category is computed from the stored accuracy, which is rounded half up to whole
  metres, so the two can never disagree: 50.4 m is stored as 50 (High), 50.5 m as 51
  (Medium). *Assumption:* PAXAFE wants the category to match the stored value rather than
  the unrounded reading.
- **Rationale.** GPS and good WiFi fixes (5–31 m in the samples) are High; a cell fix
  (500 m, sample #7) is Medium. Easy to change in one place.

## ADR-017: Address parsing

- **Assumption.** `FormattedAddress` follows a US-style comma format:
  `street, locality, ST 12345, Country`.
- **Decision.** Best effort. The last part is the country. If the part before it matches
  `^[A-Z]{2} \d{5}(-\d{4})?$`, it's the state and postal code. The part before that is the
  locality. Any remaining leading parts form the street. `"London, UK"` becomes locality +
  country. Anything unparseable keeps only `full_address`. `full_address` is always kept.
- **Note.** The PAXAFE example sets `street: null` for "114 Hunts Point Market, …". We
  populate the street, because the schema describes it as "Street address". This is a
  documented, deliberate difference from the example.

## ADR-018: Account isolation

- **Requirement.** `AccountId` is described as being "for data segregation".
- **Decision.** The account comes from the API key. A payload `AccountId` that disagrees
  is `rejected` (account mismatch); one that's absent falls back to the key's account.
  `account_id` is a required column on every table and leads the natural keys
  (`UNIQUE (account_id, provider, device_imei, timestamp_ms)` on both reading tables) and
  the natural-key lookup indexes. Composite foreign keys on `(account_id, id)` keep events,
  readings and conflicts inside one account. Unique keys on globally unique values
  (surrogate ids, `key_hash`, `receive_seq`) and the sweeper's status indexes are not
  tenant-prefixed. The status endpoint returns `404` across accounts.
- **Rationale.** Without `account_id` in the natural key, one tenant could pre-insert a
  reading for another tenant's device and turn the genuine one into a "conflict".
- **Deferred.** Postgres row-level security as defence in depth.

## ADR-019: API key authentication

- **Requirement.** "Handles authentication via API key."
- **Decision.** `x-api-key` header. Keys are `pxk_` plus 32 random bytes, shown once at
  creation, stored as `sha256` with a `key_prefix` for identification. Keys can be revoked
  individually. One or more keys per account.
- **Rationale.** High-entropy keys don't need slow password hashing. Lookup by hash is O(1)
  and leaks nothing through timing.

## ADR-020: Light validation at the webhook

- **Decision.** The webhook checks only auth, size (64 KiB), and that the body is a JSON
  object. Content validation is the worker's job. If SQS is down, it still replies `202`.
- **Rationale.** The webhook's only job is to never lose data and to answer fast.
- **Consequences.** The sender learns about content problems from the status endpoint.

## ADR-021: Deployment: Render + AWS SQS

- **Decision.** The API runs as a Render web service and the worker (with the sweeper) as a
  Render background worker, on Render Postgres. SQS and its DLQ run in AWS behind a
  least-privilege IAM user.
- **Verified (Phase 7).** Two Starter services (web and background worker) in Virginia and
  a free Postgres 16 instance, which expires after 30 days (2027-01-19). The fallback of
  running the worker in the web process was not needed. The mock sender is hosted on Vercel.
- **Later change.** The web service was moved to Render's Free plan on 2026-12-20. It
  sleeps after 15 idle minutes, so the first request after that takes about a minute, and
  its CPU quota (0.15 CPU, measured) caps webhook throughput at about 16 requests/s
  (PERFORMANCE.md). The worker stays on Starter.

## ADR-022: Mock sender credential strategy

- **Context.** The sender is public. A key embedded in frontend code or the repo is
  readable by anyone.
- **Proposal.** The sender has a small server-side component that holds the keys for
  account 478 and account 999 in environment variables. The browser selects a *profile*
  ("account 478", "account 999", "invalid key"), never a key. Access requires a demo
  passcode shared in the submission email, and sends are rate-limited. This shows correct
  routing (#10 with account 999) and mismatch behaviour (#10 with account 478) without
  exposing keys. Keys are revocable after review.
- **Alternative.** A static page where the reviewer pastes a key at runtime (kept in
  memory only). Simpler, but it needs CORS on the API and is clumsier to demo.
- **Decision (Phase 6, 2026-12-20, confirmed by the user).** The proposal as written, built
  in full now rather than in Phase 8: keys in server env vars behind `server-only`
  modules; profiles `account-478`, `account-999`, `invalid-key` (a fixed well-formed key
  that matches no account); a demo passcode that sets an HMAC-signed HttpOnly,
  SameSite=Strict session cookie (12 h); per-IP rate limits on sends, status reads and
  passcode attempts. Upstream calls don't follow redirects and the status URL is built
  from a validated UUID, so the key can't be sent anywhere else.
- **Consequences.** The rate limiter is in memory (per instance); fine for one demo
  instance. A build-time check (`npm run check:bundle` in the sender) proves no secret
  reaches the browser. The API needs no CORS.

## ADR-023: Two independent repositories

- **Requirement.** "Two GitHub repos (Integration API + Mock Sender)."
- **Decision.** Two independent repos that share no code. The mock sender talks to this
  API only over HTTP. Each repo copies the fixtures it needs (byte-identical,
  checksummed) and carries its own docs. This log covers both apps: ADR-022 and ADR-030
  are the sender's.

## ADR-024: Plain SQL with psycopg; SQL migrations

- **Decision.** psycopg 3 with `psycopg_pool`, hand-written SQL in one repository module,
  and numbered `.sql` migrations applied by a small runner.
- **Rationale.** The hard parts here (conditional transitions, `ON CONFLICT`, `FOR UPDATE`
  lock ordering) are SQL. An ORM would hide exactly what reviewers need to see.

## ADR-025: Field-mapping choices the schemas leave open

- **Requirement (from schema descriptions).** `device_id` ← `DeviceName`;
  `device_imei` ← `DeviceId`; `timestamp` ← `EntryTimeEpoch`; `provider` = `Tive`.
- **Decisions and assumptions.**
  - `type` = `Active` (the schema says "Active for real-time trackers").
  - `temperature` comes from the main `Temperature` sensor. The probe value goes to our own column.
  - Top-level `DeviceId` wins over `Shipment.DeviceId` (they differ in samples #1 and #8).
  - `location_source`: `gps → GPS`, `wifi → WiFi`, `cell → Cellular` (the example uses `WiFi`).
  - Fields Tive doesn't provide are `NULL`: `altitude`, `tilt`, `box_open`,
    `cellular_network_type`, `cellular_operator`.

## ADR-026: Optional-field violations null the field, not the part

- **Context.** ADR-010 decides which *part* survives. We also need a rule for a bad
  optional field, such as battery 101, humidity 100.1, or an unknown `LocationMethod`.
- **Decision.** **Core fields** (sensor: `Temperature.Celsius` type; location: `Latitude`,
  `Longitude`) invalidate their part. **Optional fields** that violate their type or range
  become `NULL` with a warning, and the rest of the part is stored.
- **Rationale.** Consistent with partial acceptance: one bad auxiliary value shouldn't
  discard a valid temperature or position.
- **Consequences.** Warnings carry the raw value, so nothing is lost silently.

## ADR-027: Transformer validation details (Phase 1)

Choices made while implementing the transformer that the earlier ADRs didn't settle.

- **Warnings only for values we store.** Sample #8's `Temperature.Fahrenheit` is a string,
  but Fahrenheit is never stored (ADR-008), so it gets no warning. This changes the planned
  TEST_MATRIX row for #8. Otherwise every numeric field in the payload, including
  `Shipment.*`, would need checking for consistency.
- **Strict integers.** Integer fields (`EntryTimeEpoch`, battery, Wi-Fi count, `AccountId`)
  must be JSON integers: `65.0` is refused. Optional integers accept a clean integer string
  with a warning (ADR-013). `EntryTimeEpoch` accepts no strings: it is part of the natural
  key, so we never guess.
- **Malformed `AccountId` is an identity error.** An absent `AccountId` means "use the
  key's account". A present but non-integer one (`"999"`) is refused, so a formatting
  quirk can't skip the account-mismatch check (ADR-018).
- **JSON parsing refuses ambiguity.** `loads` rejects `NaN`/`Infinity` (Python accepts them,
  JSON doesn't) and duplicate keys (Python silently keeps the last). Phase 3/4 must parse
  with `app.transform.loads`.
- **Ranges are checked on the value as sent**, before rounding (humidity 100.04 is out of
  range). Probe fault codes are matched exactly, before rounding (327.674 is a real 327.67).
- **Coordinates are not rounded.** The px schema gives no decimal places. *Phase 2 must use
  a column type that doesn't round them silently* (e.g. unconstrained `numeric`).
- **Not enforced or not reported, on purpose:**
  - accelerometer ±1: only the Tive schema's *description* says so, and sample #6 has Z = 1.001;
  - `EntityName` ≠ `DeviceName`: normal, since EntityName is user-editable (sample #13);
  - `Shipment.DeviceId` ≠ `DeviceId`: top level wins (ADR-025), no warning (samples #1, #8).
    *Assumption:* a shipment record can name another tracker.
- **Accuracy uses `Meters` only;** Kilometers/Miles are not converted when Meters is missing.
- **`LocationMethod` is case-sensitive** (the Tive enum is lower case).
- **Output types.** Rounded values are `Decimal` with exactly the spec's scale (`0.990`,
  `-100.00`); whole-number fields are `int`, so they validate as JSON Schema `integer`.
  Negative zero is normalized to zero.
- **Result shape.** `TransformResult` keeps identity errors, per-part errors and warnings in
  separate tuples of `Issue(code, field, message, raw)`. `result.sensor` and
  `result.location` are the px records themselves. The probe value and shipment IDs are
  separate fields on the result (`probe_temperature`, `shipment_id`, `public_shipment_id`),
  not inside the records, so the records match the px schemas exactly; each is `None` when
  its record is invalid.

## ADR-028: Pydantic models for the Tive input and PAXAFE output

**Context.** Phase 1 first read the Tive payload field by field with hand-written readers
(`fields.py`, `identity.py`) and built the output records as plain dicts. Neither the
fields we read nor the fields we produce were visible as Python types, and the output
was only checked by tests.

**Decision.** Pydantic models at both edges, where data enters and where it leaves.

*Output (`models.py`).* `SensorRecord` and `LocationRecord` (with `Accelerometer`, `Tilt`,
`Address`) mirror the px schemas field for field: the same enums as `Literal`s and the same
numeric bounds as `Field(ge=, le=)`. They are:
- **strict**, so a value of the wrong type is refused, not converted (non-strict pydantic
  would turn `"10.5"` into `10.5` and `1` into `True`, overriding ADR-013);
- **frozen**, so a record can't be changed once built;
- **closed** (`extra="forbid"`), so unknown fields are refused. The px schemas themselves
  allow extra fields; the models are deliberately tighter.

Decimal fields serialize as JSON numbers. Pydantic's default writes Decimals as strings
(`"10.08"`), which would fail the px schemas.

*Input (`payload.py`).* `TivePayload` and its nested sections use Tive's own field names.
A plain model accepts or rejects a payload as a whole, but ADR-010 and ADR-026 need finer
outcomes, so each field declares one of four policies through pydantic validators:

| Policy            | Fields                         | A bad value means                     |
|-------------------|--------------------------------|---------------------------------------|
| identity          | DeviceId, DeviceName, epoch    | validation fails: message rejected    |
| `part(...)`       | Temperature, Location sections | that part is invalid, the other isn't |
| `Core*` types     | Celsius, Latitude, Longitude   | an error inside its part's section    |
| `Opt*`, `Section` | everything else                | field becomes None, warning recorded  |

Part errors and warnings go into a `ReadContext` passed as pydantic's validation context,
so validation itself only fails for identity problems. Our error codes are kept with
`PydanticCustomError`. Fields are declared with named types (`X: OptAccel = None`,
`Humidity: Section[HumidityIn] = None`); each field's dotted path for errors and warnings
is worked out from where it sits in the model, so no path is spelt out by hand.
Unmapped Tive fields are ignored (`extra="ignore"`) and stay in the
raw payload.

**Enforcement.**
- `test_transform_models.py` reduces each output model and its px schema to the same
  description (names, nesting, nullability, base type, enums, bounds) and requires them
  to be equal.
- `test_transform_payload.py` requires every input-model field to exist in the Tive
  schema. Without it, a misspelt field name would silently read as "always missing",
  because unknown fields are ignored.
- The existing behaviour tests passed unchanged across the rewrite (429 of them, with no
  expected value edited), which is the evidence it did not change behaviour.
- Deliberately breaking the models confirmed the tests catch it: four output-model drifts,
  and five input-model breaks (misspelt field, parts no longer independent, wrong warning,
  booleans accepted, probe fault codes ignored).

**Consequences.**
- Pydantic is now imported by the transformer; it was removed from the purity test's ban
  list. The transformer is still pure: no I/O, clock or randomness.
- The partial-acceptance rules now live in validator functions rather than plain `if`
  statements. `payload.py` explains them in one table at the top.
- Ranges are checked when reading and again by the output model. That costs nothing
  measurable and catches a mapping bug at the moment a record is built.
- **Exact input, rounded output.** `TivePayload` keeps the values Tive sent; rounding to
  the px precision is an output concern and happens in `sensor.py` / `location.py` when
  the records are built. Input bounds are pydantic `Field(ge=, le=)` constraints, checked
  on the exact value (humidity `100.04` is out of range even though it would round to
  `100.0`, ADR-027), and reported with our `out_of_range` code. The input model knows
  nothing about PAXAFE's precision. It refuses any number beyond `rules.MAX_ABS_READING`
  (10^15, an assumption: no real reading is that large), and a test proves every value
  under that limit can be rounded at every px precision, so rounding later can't fail.
  Bound errors are translated from the first pydantic error only; each field is one
  scalar with at most two bounds, so there is only ever one.

## ADR-029: Database schema details (Phase 2)

- **Context.** `migrations/001_init.sql` started from the original schema draft.
  Phase 1 showed that some values the transformer accepts would not fit the draft's column
  types, which would turn bad data into a retried database error instead of a warning.
- **Decision.** The columns are sized to what the transformer can accept, so every
  accepted value can be stored:
  - **Measurements:** `numeric(19, places)`, which holds 10^15 (`rules.MAX_ABS_READING`)
    at the px precision. The draft's `numeric(6,2)` would overflow at 10,000.
  - **Coordinates:** plain `numeric`, exact, because the transformer doesn't round them
    (ADR-027). The draft had `double precision`, which would change the stored value.
  - **Payload whole numbers** (`location_accuracy`, `wifi_access_points`): `bigint`.
    The transformer now bounds the Wi-Fi count by `MAX_ABS_READING` too. Before this it
    had no upper bound (the Phase 1 known risk).
  - **Timestamps:** `MAX_TIMESTAMP_MS` is now the last millisecond of year 9999, down from
    int64. *Assumption:* no real reading is later than that, and Postgres timestamps
    can't hold the full int64 range. A later timestamp is an identity error (rejected).
  - **`recorded_at`:** generated by `ms_to_timestamptz()`, which works in whole seconds
    plus milliseconds. The draft's `to_timestamp(ms / 1000.0)` goes through a float and is
    off by microseconds near year 9999 (checked against Postgres).
- **Decision.** The database enforces what it can on its own:
  - **Ranges and enums:** CHECK constraints for the px ranges and enums, IMEI format,
    the outcome values, and JSON arrays for errors and warnings.
  - **Account isolation:** composite foreign keys make an event's key belong to the
    event's account. A reading's source event must be in the reading's account, with the
    same `receive_seq`. A conflict row's events must be in its account.
  - **State machine:** a trigger allows only the status changes in the ARCHITECTURE §9
    diagram, and sets `status_changed_at`. The application still uses conditional
    UPDATEs (`app/db/repo.py`). The trigger is the backstop for code we haven't written
    yet (worker, sweeper, reconciliation).
  - **Conflict log:** at most one row per (winner, loser) pair, so reconciliation can
    insert with `ON CONFLICT DO NOTHING`.
- **Decision.** Migrations run with `scripts/migrate.py`:
  - each file runs once, in its own transaction, under an advisory lock;
  - a checksum per applied file is stored, and editing an applied file is refused.
- **Consequence.** Changing `MAX_ABS_READING` or a px precision means a new migration.
  The schema tests pin both: the largest accepted reading must round-trip in each column.
- **Decision (review of PR #2).** jsonb is read and written exactly. psycopg's default
  JSON handling refused `Decimal` on write (so saving any real payload crashed) and turned
  numbers into floats on read (`50.50` → `50.5`, long numbers lost digits).
  `app/db/__init__.py` registers `exact_dumps` and `jsonio.loads` once, for every
  connection. jsonb stores numbers as Postgres `numeric`, so they stay exact end to end.
- **Decision (review of PR #2).** A claim is not exclusive: redelivery must be able to
  re-claim a `processing` row. The attempt number returned by `claim` is a fencing token.
  `mark_failed` (T5) applies only if `attempts` still equals the caller's attempt, so a
  stale worker can't fail a newer attempt. T4 must do the same (Phase 4).
- **Decision (review of PR #2).** The migration runner checks every applied file's
  checksum, and refuses a pending file numbered below an applied one, before it applies
  anything.
- **Consequence.** API key prefixes are 12 characters (`pxk_` plus 8), not the draft's 8, so
  logged prefixes tell keys apart.

## ADR-030: Mock sender stack and status response contract

- **Decision (stack, confirmed by the user 2026-12-20).** The sender is Next.js 16 (App
  Router) with TypeScript, vitest and ESLint. Route handlers are the server-side component
  ADR-022 needs; the UI is client components. Chosen over a second FastAPI app for a
  conventional, independently deployable web app (Vercel or Render, decided in Phase 8).
  Consequence: the two repos use different languages, so sharing code between them isn't
  even possible, which ADR-023 wants anyway.
- **Decision (local tooling).** Versions are pinned to what runs on Node 22.3 (vitest 4,
  ESLint 9, TypeScript 5); the package declares `node >= 22`.
- **Proposed (status response).** The body of `GET /api/ingestions/{id}` wasn't specified
  beyond "status, outcomes, errors, warnings, the stored PAXAFE records, conflicts"
  (TEST_MATRIX L3). The sender proposes the shape in ARCHITECTURE §4 and codes against it
  defensively: only a string `status` is required; every other field is optional; errors
  may be grouped by part or flat. Phase 3 should adopt it or change both docs
  deliberately. Also proposed: the 202 body's `status_url` is a path relative to the API
  base URL. The sender never follows it (it builds the URL from the id).
- **Decision (mock API).** Until Phase 3 exists, the sender is developed and tested
  against `mock-api/` in its own repo: the HTTP contract only, with no transformation and
  only the two ingestion-level rejections (no `DeviceId`, account mismatch). It must
  never be used to judge integration accuracy.
- **Decision (sample fidelity).** Sample mode slices each payload's text out of the
  fixture file instead of re-serializing it, because `JSON.stringify` rewrites numbers
  such as `-0.250` and the API keeps exact decimal text (ADR-014).

## ADR-031: HTTP API details (Phase 3)

- **Context.** ADR-030 proposed the status shape and the 202 body. Phase 3 adopts both,
  with the differences below. Each is recorded here so the sender (PR #1,
  `docs/api-contract.md`) can adopt it in the same change. The sender parses
  defensively, and the smoke test showed none of these differences breaks it today.
- **Differences from the sender's proposal** (to copy into `docs/api-contract.md`):
  1. **`errors` has a fourth group, `processing`.** It holds worker failures recorded by
     T5 (`{"code", "message"}`), which belong to no part. The other groups are
     `identity`, `sensor` and `location`, and all four are always present, even when
     empty. *Storage:* each element of `ingest_events.errors` is an Issue plus a `part`
     key. An element without `identity`/`sensor`/`location` as its part goes in
     `processing`. Phase 4 must write `part`.
  2. **A new `400` case:** a payload Postgres can't store. The codes are `unstorable_text`
     (NUL or an unpaired surrogate), `number_out_of_range` (outside Postgres `numeric`)
     and `too_deep` (nesting beyond 64 levels). Nothing is stored. These are refused, not
     stored as something else, because a changed copy wouldn't be the raw payload.
  3. **Error bodies** for 400, 401, 404, 413 and 503 are
     `{"error": {"code", "message"}, "request_id"}`. The sender doesn't parse them; it
     shows them raw.
  4. **`metadata.probe_temperature`** is a string with the exact decimal, as proposed.
     In Phase 3 every `metadata` value is `null`, because Phase 4 stores them.
- **Decision: what the 202 `status` means.** It reports whether the event is on the
  queue, not its live state. `queued` means the SQS send succeeded; `received` means it
  failed and the sweeper will enqueue the event. If a worker claims the event between
  the send and T2, T2 changes nothing and the answer is still `queued`. The live status
  (`processing`) is what `status_url` returns. The sender must not resend after a 202 of
  either kind.
- **Decision: pending events.** While an event is `received`, `queued` or `processing`,
  the status body has `outcomes: null`, all four error groups empty, `warnings: []`,
  `sensor` and `location` `null`, every `metadata` value `null`, and `conflicts: []`.
- **Decision: order of checks.**
  1. Key: `401`, before the body is read. A missing key needs no database; looking a key
     up does, so a database outage gives `503`, not `401`.
  2. Size: `413`, enforced while the body is streamed, so a chunked or lying body is
     never held in memory.
  3. JSON object: `400`.
  4. Storable: `400`.
  5. T1: `503` if the database fails.
  6. SQS send.
  7. T2: a database failure here is only logged; the message is already queued.
- **Decision.** A malformed id in `GET /api/ingestions/{id}` gets `404`, the same as an
  unknown id or another account's id. `GET /health` checks only Postgres. With the queue
  down the API still accepts (202 `received`), so it is still healthy.
- **Decision.** Responses are written with the exact JSON writer (`app/db/jsonb.py`), so
  Decimals go out as exact JSON numbers, never via float. `payload_sha256` is the SHA-256
  of the canonical form: sorted keys, exact numbers. A resend with a different key order
  gets the same hash.
- **Decision.** Logs are JSON lines. Each line carries the `request_id` of the request
  that produced it, also returned as `X-Request-ID`. Keys are never logged; the access
  line logs `key_prefix`. A test checks keys are absent from logs and responses, and the
  smoke test checked the API container's logs.
- **Assumption.** The body is parsed whatever its `Content-Type` (TEST_MATRIX).

## ADR-032: Pydantic response models for OpenAPI; responses built as before

- **Context.** Response bodies were plain dicts, so `/openapi.json` described every body as
  "any object", Swagger had no Authorize button, and nothing tied the documented shape to
  the real bodies.
- **Decision: models document, dicts serialize.** `app/api/models.py` defines
  `WebhookResponse`, `IngestionStatusResponse`, `HealthResponse` and `ErrorResponse` (with
  `Outcomes`, `ErrorGroups`, `Issue`, `ProcessingError`, `Metadata`, `Conflict`). They are
  registered as `response_model` / `responses` on the routes and generate the OpenAPI
  document. The endpoints still build plain dicts and write them with `exact_dumps`,
  exactly as before; FastAPI does not apply `response_model` to a returned `Response`.
- **Why not build the models at runtime.** An earlier version did this and it was
  removed. `sensor`/`location` are validated by the transformer before they are stored, so
  revalidating them on every status poll is redundant work. It also needed extra code to
  keep numbers exact: jsonb returns `Decimal("40")` as `40`, which the strict px models
  refuse, and Pydantic's JSON mode writes Decimals as floats.
- **Decision: reuse, don't copy.** `sensor` and `location` are documented as the
  transformer's `SensorRecord` and `LocationRecord`.
- **How drift is prevented.** Contract tests validate real HTTP responses (all 13 samples
  pending and processed, and every error path) against the generated OpenAPI schemas, and
  compare the documented schemas with independent sources (px schemas, the migration's
  CHECK lists, the raised error codes). The models are closed (`additionalProperties:
  false`), so an undocumented field in a response fails those tests.
- **Decision: OpenAPI details.** `x-api-key` is an `apiKey` security scheme
  (`APIKeyHeader(auto_error=False)`, documentation only; `authenticate` still decides `401`,
  so the webhook's check order is unchanged). Each route lists exactly the status codes it
  sends; FastAPI's default `422` is removed because a malformed request is answered `400`.
  The webhook's request body is documented by hand (any JSON object, as ADR-020) with
  three supplied samples as examples, re-inserted after generation because FastAPI drops
  `null` values from hand-written fragments.
- **Not covered.** Responses that FastAPI or Starlette produce themselves (unknown route
  `404 {"detail": ...}`, `405`, an unhandled `500`) are outside the contract and not
  documented.
