# Test matrix

Owner of **expected behaviour**. Executable tests are the final authority. When a test
and this file disagree, fix whichever one is wrong deliberately; never quietly change the
test. Rationale for each rule is in [DECISIONS.md](DECISIONS.md) (ADR-nnn).

Three levels, kept apart on purpose (ADR-011):

| Level | Scope | Needs | Location |
|---|---|---|---|
| **L1 Transform** | Pure `transform(payload) → TransformResult` | Nothing | `tests/unit/` |
| **L2 Ingestion** | Worker processing against real Postgres: accounts, duplicates, conflicts, status | Postgres (`paxafe_test`) | `tests/integration/` |
| **L3 End to end** | HTTP → SQS → worker → status endpoint | Postgres + ElasticMQ (test queues) | `tests/integration/test_pipeline.py` |

Every L1 output must also validate against `px-sensor-schema.json` /
`px-location-schema.json` (fixture copies in the repo).

## L1: transform, per sample

Fixed outputs for every valid sensor: `provider=Tive`, `type=Active`, `tilt=null`,
`box_open=null`. Fixed outputs for every valid location: `altitude=null`,
`cellular_network_type=null`, `cellular_operator=null`. Values below are after
normalization and half-up rounding (ADR-014). "—" means null.

### Identity and normalization

| # | Name | `device_id` / `device_imei` | `timestamp` (ms) | Warnings | Identity result |
|---|---|---|---|---|---|
| 1 | Standard Temperature Shipment | A571992 / 863257063350583 | 1739215646000 | — | ok |
| 2 | Device A571992 Reading | A571992 / 863257063350583 | 1739215646000 | — | ok |
| 3 | GPS Location Shipment | B234567 / 866088073468440 | 1739302046000 | — | ok |
| 4 | Vaccine Shipment Checkpoint | B234567 / 866088073468440 | 1739305646000 | probe fault code 327.67 | ok |
| 5 | Device Name Only | — | 1739215646000 | — | **error: `DeviceId` missing** |
| 6 | Biologics Replenishment | E567890 / 866088073468443 | **1739561246000** | epoch in seconds ×1000 | ok |
| 7 | Cellular Location Only | C345678 / 866088073468441 | 1739388446000 | probe fault code -32768 | ok |
| 8 | Standard Temp Shipment Update | A571992 / 863257063350583 | 1739216546000 | numeric strings: `Temperature.Celsius`, `Cellular.Dbm` (`Temperature.Fahrenheit` is also a string but isn't stored, so no warning; ADR-027) | ok |
| 9 | Device A571992 Follow-up | A571992 / 863257063350583 | 1739215646000 | — | ok |
| 10 | Clinical Supply Shipment | F678901 / 866088073468444 | 1739734046000 | — | ok (`AccountId` 999 passed through as metadata) |
| 11 | Minimal Data Payload | D456789 / 866088073468442 | 1739474846000 | — | ok |
| 12 | Vaccine Shipment Southbound | B234567 / 866088073468440 | 1739647646000 | `EntryTimeUtc` differs from epoch by −5 h; epoch used | ok |
| 13 | Entity and Device Name | — | 1739215646000 | — | **error: `DeviceId` missing** (`DeviceName`≠`EntityName` is normal, since EntityName is user-editable; not reported) |

When identity fails (#5, #13), neither part is evaluated.

Probe values (ours, not in the px record) and `shipment_id` / `public_shipment_id` are
returned beside the px records (`SensorPart.probe_temperature`, `LocationPart.shipment_id`).

### Sensor part

| # | temp | humidity | light | accel x / y / z / magnitude | probe (ours) | Result |
|---|---|---|---|---|---|---|
| 1 | 10.08 | 38.7 | 0.0 | -0.563 / -0.438 / 0.688 / 0.990 | 9.94 | valid; equals the px-sensor schema example |
| 2 | 10.00 | — | — | accelerometer — | 10.13 | valid |
| 3 | 4.50 | 55.3 | 125.5 | 0.125 / -0.250 / 0.980 / 1.012 | 3.88 | valid |
| 4 | 4.63 | 55.0 | 0.0 | 0.125 / -0.250 / 0.976 / 1.010 | — (fault) | valid |
| 6 | 5.25 | 47.2 | 0.0 | 0.031 / -0.062 / 1.001 / 1.003 | 5.00 | valid |
| 7 | -18.50 | 25.0 | 0.0 | 0.000 / 0.000 / 0.995 / 0.995 | — (fault) | valid |
| 8 | 10.50 | 39.1 | 0.0 | -0.500 / -0.438 / 0.750 / 0.991 | 10.25 | valid (coerced) |
| 9 | 10.00 | — | — | accelerometer — | 9.88 | valid |
| 10 | 6.13 | 41.0 | 3.2 | -0.063 / 0.016 / 0.996 / 0.998 | 6.00 | valid |
| 11 | 22.00 | — | — | accelerometer — | — (both null, no warning) | valid |
| 12 | 4.75 | 54.8 | 0.0 | 0.094 / -0.188 / 0.984 / 1.008 | 4.63 | valid |

### Location part

| # | lat, lon | accuracy / category | source | address (street · locality · state · postal · country) | battery | dBm | wifi | shipment_id / public | Result |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 40.810562, -73.879285 | 23 / High | WiFi | 114 Hunts Point Market · Bronx · NY · 10474 · USA | 65 | -100.00 | 5 | CL-13686/PHARMA-SHIP/COLD-LOGISTICS / 40X614N4WC | valid (street differs from the px example, ADR-017) |
| 2 | 95.0, -73.0 | — | — | — | — | — | — | — | **invalid: latitude out of range** |
| 3 | 37.7749, -122.4194 | 5 / High | GPS | — · San Francisco · CA · 94102 · USA | 82 | -75.00 | 0 | INV-45678/VACCINE-BATCH / 7YK832MNP1 | valid |
| 4 | 37.5407, -77.4360 | 5 / High | GPS | — · Richmond · VA · 23219 · USA | 82 | -74.00 | 0 | INV-45678/VACCINE-BATCH / 7YK832MNP1 | valid |
| 6 | 37.9716, -87.5711 | 8 / High | GPS | — · Evansville · IN · 47708 · USA | 74 | -78.00 | 0 | PO-88213/BIOLOGICS-LANE / 3MQ7R2TX8K | valid |
| 7 | 51.5074, -0.1278 | 500 / Medium | Cellular | — · London · — · — · UK | 45 | -90.00 | 0 | — / — | valid |
| 8 | 40.81091, -73.87902 | 25 / High | WiFi | 114 Hunts Point Market · Bronx · NY · 10474 · USA | 64 | -100.00 (coerced) | 5 | CL-13686/… / 40X614N4WC | valid |
| 9 | 40.0, -200.0 | — | — | — | — | — | — | — | **invalid: longitude out of range** |
| 10 | 43.0731, -89.4012 | 31 / High | WiFi | — · Madison · WI · 53703 · USA | 58 | -88.00 | 6 | MW-20441/CLINICAL-SUPPLY / 9PL4WD6ZQ2 | valid |
| 11 | 35.6762, 139.6503 | — / — | — | address — | — | — | — | — / — | valid |
| 12 | 35.2271, -80.8431 | 6 / High | GPS | — · Charlotte · NC · 28202 · USA | 76 | -72.00 | 0 | INV-45678/VACCINE-BATCH / 7YK832MNP1 | valid |

## L2: ingestion (stateful), per sample

Default context: the samples processed **in file order**, each with an **account 478**
key, on an empty test database.

| # | Status | Sensor outcome | Location outcome | Notes |
|---|---|---|---|---|
| 1 | processed | stored | stored | |
| 2 | conflict | conflict (kept #1) | invalid | `reading_conflicts`: temperature 10.08 vs 10.00, probe 9.94 vs 10.13, … |
| 3 | processed | stored | stored | |
| 4 | processed | stored | stored | probe warning |
| 5 | rejected | — | — | identity error |
| 6 | processed | stored | stored | seconds warning |
| 7 | processed | stored | stored | probe warning |
| 8 | processed | stored | stored | coercion warnings; different timestamp from #1 (19:42), so no clash |
| 9 | conflict | conflict (kept #1) | invalid | |
| 10 | **rejected** | — | — | `account_mismatch`: payload 999 vs key 478 |
| 11 | processed | stored | stored | no `AccountId` → key's account |
| 12 | processed | stored | stored | timestamp-mismatch warning |
| 13 | rejected | — | — | identity error |

Context variants (each a separate test):

| Variant | Expected |
|---|---|
| #10 with an **account 999** key | processed; sensor and location stored under account 999 |
| #2 processed **before** #1 (receive order #1 then #2) | #1 still wins. #2 first stores its sensor (`partial` for a moment); processing #1 replaces it and reconciliation relabels #2. Final: #1 processed; #2 conflict (sensor conflict, location invalid). One `reading_conflicts` row. |
| #2 **received** before #1 | #2's sensor wins (earliest received). #1 → conflict for sensor, stored for location → status `conflict`. Proves the rule is receive-order, not file-order. |
| #1, #2, #9 in every processing permutation (same receive order) | Identical final readings and conflict set |
| #1 sent twice (receive A then B) | B → `duplicate` (both parts), A → processed, in **either** processing order; no new rows; reading source = A |
| #1 resent with only Fahrenheit changed | `duplicate` (ADR-008) |
| #1 resent with a different probe value | sensor `conflict`, location `duplicate` → status `conflict` |
| Same IMEI + timestamp under accounts 478 and 999 | both stored independently, no conflict |

### Earliest-received permutations (Phase 0 review, finding 2)

Three events share one natural key. Only their sensor data differs; locations are
identical. Receive order: **e1 = value A, e2 = value B, e3 = value A**. Each processing
order is a separate test. Intermediate states show reconciliation at work. Every order must
end in **the same final state**:

- sensor reading = **A**, source = **e1**
- sensor outcomes: e1 `stored`, e2 `conflict`, e3 `duplicate`
- location outcomes: e1 `stored`, e2 `duplicate`, e3 `duplicate`
- statuses: e1 `processed`, e2 `conflict`, e3 `duplicate`
- `reading_conflicts` lists e2 vs e1 (any earlier, superseded clashes are kept as history)

| Processing order | Sensor outcomes after each step (s = stored, d = duplicate, c = conflict) |
|---|---|
| 1, 2, 3 | e1:s → e1:s e2:c → e1:s e2:c e3:d |
| 1, 3, 2 | e1:s → e1:s e3:d → e1:s e2:c e3:d |
| 2, 1, 3 | e2:s → e1:s e2:c → e1:s e2:c e3:d |
| 2, 3, 1 | e2:s → e2:s e3:c → e1:s e2:c e3:d |
| 3, 1, 2 | e3:s → e1:s e3:d → e1:s e2:c e3:d *(the order that broke the first design: it ended with B)* |
| 3, 2, 1 | e3:s → e2:s e3:c → e1:s e2:c e3:d |

Phase 4 runs every permutation against Postgres for A/B/A, B/A/A and A/A/A. It
also exhausts the 64 combinations of sensor and location validity across three
events and checks all six processing orders for each. It compares the final stored
readings, source events, statuses and per-part outcomes. Separate cases cover
concurrent completion, independent part winners, a conflicting worker commit during
a status read and a failed sweeper publish that leaves a later event eligible in
the same pass. Historical conflict pairs may differ by processing order.

## L3: end to end

| Case | Expected |
|---|---|
| POST all 13 samples (account 478 key) | Every response `202` with an `ingest_event_id`. Final statuses match the L2 table. |
| POST #10 with an account 999 key | `202` → processed |
| `GET /api/ingestions/{id}` | Status, outcomes, errors, warnings, the stored PAXAFE records (validate against the px schemas), conflicts |
| `GET /api/ingestions/{id}` with another account's key | `404` |
| `GET /health` with services up | `200`, database ok, SQS ok |

## Edge cases

### HTTP and authentication (L3)

| Case | Expected |
|---|---|
| No `x-api-key` | `401`, nothing stored |
| Unknown key / revoked key | `401` |
| Empty body, invalid JSON, JSON array, JSON string | `400`, nothing stored |
| Body larger than 64 KiB | `413`, nothing stored |
| Wrong `Content-Type` but valid JSON | Accepted. Assumption: we parse the body regardless of content type. |
| Database unavailable | `503`, nothing stored |
| SQS unavailable | `202`, row `received`; the sweeper enqueues it later |
| Text with NUL / unpaired surrogate; number beyond Postgres `numeric`; nesting > 64 | `400` (`unstorable_text`, `number_out_of_range`, `too_deep`), nothing stored |
| Worker claims the event before the webhook's T2 | `202` `queued`; the row stays `processing` |
| Another account's event, an unknown id, a malformed id | `404`, identical bodies for the first two |

### Field validation (L1)

| Case | Expected |
|---|---|
| `DeviceId` 14 digits, 16 digits, or contains letters | identity error |
| `DeviceName` missing or empty | identity error |
| `EntryTimeEpoch` missing, negative, float, string, or **boolean `true`** (a Python `int`) | identity error |
| `EntryTimeEpoch` = 99999999999 / 100000000000 | seconds (×1000) / milliseconds (threshold, ADR-012) |
| Latitude exactly ±90, longitude exactly ±180 | valid |
| Latitude 90.000001 | location invalid |
| Latitude as a clean numeric string `"40.5"` | coerced + warning, valid |
| `Temperature` missing, or `Celsius` = `"abc"` | sensor invalid, location still evaluated |
| `Temperature.Celsius` = null | sensor valid, `temperature` null (px allows null) |
| Humidity 100 / 100.1 | 100.0 / null + warning (ADR-026) |
| Battery 101 or `"full"` | `battery_level` null + warning; location still valid |
| `Dbm` = -151 | `cellular_dbm` null + warning |
| `LocationMethod` = `"bluetooth"` | `location_source` null + warning |
| Accuracy 50 / 50.4 / 50.5 / 500 / 501 | High / High (50) / Medium (51) / Medium / Low. Integer rounding is half-up. |
| Rounding: 0.0005 → 0.001; -0.0005 → -0.001; 2.675 → 2.68 (2 dp); 38.70000076293945 → 38.7 | exact, from the JSON text value |
| Probe 327.67 / -32768 / 327.66 | null+warn / null+warn / 327.66 |
| Unknown extra top-level fields | ignored, kept in the raw payload |
| `Temperature.Fahrenheit` / `ProbeTemperature.Fahrenheit` malformed | ignored, no warning (not stored; ADR-027) |
| Any number NaN / ±Infinity (as a Python float or Decimal) | core field: part invalid (`not_finite`); optional: null + warning |
| `NaN` / `Infinity` tokens or duplicate keys in the JSON text | `loads` raises `PayloadDecodeError` (ADR-027) |
| Boolean in any numeric field (`Light.Lux: false`) | not a number: core → part invalid, optional → null + warning. `false` ≠ `0` |
| `AccountId` present but not an integer (`"999"`, `478.0`, `true`) | identity error, so the account check can't be skipped (ADR-027) |
| `DeviceId` with full-width digits | identity error (`[0-9]`, not `\d`) |
| Battery `"65"` / `65.0` / `64.5` | 65 + warning / null + warning / null + warning (integers must be JSON integers) |
| `LocationMethod` `"GPS"` (upper case) | null + warning (Tive enum is lower case) |
| `Accuracy` with `Kilometers` but no `Meters` | `location_accuracy` null (Meters only) |
| Probe `327.674` | 327.67: a real value; fault codes are matched exactly, before rounding |
| Humidity `100.04` | null + warning: ranges are checked on the value as sent, not the rounded value |
| Accelerometer `Z` = 1.001 (sample #6) | kept: the ±1 range is only in the Tive schema's description |
| Latitude/longitude | exact value kept, never rounded (no decimal places in the px schema) |
| `FormattedAddress` with no commas, or a non-US format | `full_address` only, other parts null |

### Concurrency, retries and recovery (L2/L3)

| Case | Expected |
|---|---|
| Worker finishes before the webhook's `received → queued` update | Final status kept; the late update matches 0 rows |
| Same SQS message delivered to two workers at once | One set of side effects; both ack |
| Commit succeeds, `DeleteMessage` fails | Redelivery is a no-op, then ack |
| Two concurrent submissions of identical payloads | Lower `receive_seq` is `stored`, the other `duplicate`, whichever commits first |
| Two concurrent, different payloads with the same natural key | Lower `receive_seq` wins regardless of commit order; one conflict row |
| Exception on every attempt (poison) | `attempts` = 5, status `failed`, message in the DLQ |
| Worker killed between claim and commit | Redelivered after the visibility timeout, processed once |
| Row stranded in `processing` past `STRANDED_AFTER` | Sweeper re-enqueues it; `failed` once attempts reach `MAX_PROCESSING_ATTEMPTS` |
| Row stranded in `received` (SQS was down) | Sweeper enqueues it, status `queued`, then processed |
| Sweeper and webhook both enqueue | Extra message is a no-op |
| Operator redrives a `failed` event from the DLQ | `failed → processing → final` |
| Deadlock between two workers | One aborts, its message is redelivered, final state is correct |

## Phase 8A concurrency and reliability tests (implemented)

The tests run locally on `paxafe_test` and ElasticMQ, never on hosted resources. They are in `tests/integration/test_concurrency.py` (in-process, explicit transactions) and `tests/integration/test_worker_processes.py` (two real worker processes run through `worker_harness.py`, which pauses each worker inside T4 until told to commit).

**Synchronization.** Each test holds a transaction open just before COMMIT on purpose, then confirms through `pg_blocking_pids` that the competing session is waiting on exactly that holder. A process reports `start`/`ready` on a pipe, and the test sends messages one at a time, so a paused worker can't take the next one. There are no fixed sleeps; deadlines only bound a failure. Test sessions set `lock_timeout`, so a broken lock fails the test instead of hanging it. All outcomes are checked in the tables (`ingest_events`, `*_readings`, `reading_conflicts`) and the queues.

| Area | Verifies |
|---|---|
| Concurrent duplicates and conflicts | Two T4s on the same reading key, run both ways round (earlier event holds the lock first, or later one does), for a duplicate and for a conflict. The waiter blocks on the holder, then reconciles. The earliest-received event is always `stored`, the later one is `duplicate` or `conflict` (location `duplicate`), and a conflict row exists only for a conflict |
| Out-of-order processing across processes | The later event reaches worker A first and holds the reading. The earlier event goes to worker B, which waits on A, then takes the reading over. The same final rows as above |
| Transaction rollback | The earlier event's T4 rolls back while the later one waits. The later one becomes `stored`. When the earlier one is redelivered (attempt 2) it takes the reading back and the later one becomes `conflict` |
| Stale fencing tokens | While attempt 2 is inside T4, attempt 1's T4 and T5 are refused at once. A third delivery's claim waits for attempt 2's commit and then gets nothing. The event ends `processed`, attempts 2, with no errors |
| Worker crash | Worker A is SIGKILLed between T4 and COMMIT. Its backend goes away, and the row is still `processing` with 1 attempt and no readings. The message becomes visible again (its visibility is forced to 0 to stand in for the 60 s timeout), worker B finishes it as attempt 2, and the DLQ stays empty |
| Concurrent sweepers | Sweeper 1 is stopped mid-send holding one event's lock. Sweeper 2 skips that event and takes the other two. Every event is sent exactly once and ends `queued` |
| Sweeper vs worker | A slow but live T4 on an event that looks stranded (`processing` for 16 minutes) is skipped by the sweeper. A claim made while the sweeper re-enqueues an event waits for its commit, then gets attempt 2 |
| Tenant isolation | With account 478's event held mid-T4, account 999's event for the same IMEI and timestamp finishes T4 on the other process without waiting. Both are `stored` as separate readings with no conflict. A later 478 event, reconciled after both have committed, conflicts only with 478's event |

Deliberate breaks of production code, each reverted afterwards:

| Break | New tests that failed |
|---|---|
| Sweeper without `SKIP LOCKED` | 2 (two sweepers; sweeper vs live T4) |
| T4 own-row check ignores `attempts` (no fencing) | 1 (stale attempts) |
| Reading upsert always overwrites (no earliest-wins) | 2 (earlier-holds duplicate and conflict) |
| Reconciliation query ignores `account_id` | 1 (tenant isolation) |
| Sweeper's final UPDATE without the status/attempts guard | 0, and none possible: the sweeper holds the row `FOR UPDATE` from its SELECT to its UPDATE, so the guard is defence in depth behind that lock |

**Observation, not a defect:** a worker killed during a 20 s long poll can leave its receive request open, and ElasticMQ (and SQS) can hand the next message to that dead connection. The message is then delayed by the visibility timeout (60 s), not lost. The harness shortens its poll to 1 s and stops with SIGTERM for this reason. In production, Render stops the worker with SIGTERM, which shuts it down cleanly (Phase 5).


## API response contracts (implemented, ADR-032)

The models document the API; responses are still built as dicts. These tests keep the two
in step. Expected values come from outside the code under test: the supplied px schemas
and samples, the migration's CHECK constraints, and the error codes raised in `app/api/`.

| Check | Test |
|---|---|
| Each route documents exactly the status codes it sends (no default `422`) | unit `test_each_route_documents_exactly_the_status_codes_it_sends` |
| `x-api-key` is the only security scheme; webhook and status need it, `/health` doesn't | unit `test_the_api_key_header_is_the_only_security_scheme` |
| Every error code raised in `app/api/` is in `ErrorCode`, and no others | unit `test_every_error_code_the_api_raises_is_in_the_contract` |
| Status and outcome enums equal the database's CHECK lists | unit `test_status_and_outcome_enums_match_the_database` |
| Swagger's `SensorRecord` / `LocationRecord` match the supplied px schemas (fields, px-required keys, nullability, base types) | unit `test_swagger_shows_the_px_records_field_for_field` |
| Request examples equal supplied samples 1, 7 and 11, nulls included | unit `test_request_examples_are_the_supplied_samples_verbatim` |
| All 13 samples: 202 and pending bodies, then processed bodies, validate against the OpenAPI schemas; records validate against the px schemas and match the stored rows digit for digit | integration `test_every_sample_matches_the_documented_schemas_before_and_after_processing` |
| 400, 401, 404, 413 and 503 bodies validate against `ErrorResponse`; `request_id` equals `X-Request-ID` | integration `test_error_bodies_…`, `test_an_unreachable_database_…` |
| The mock sender's parsing rules still hold | integration `test_the_mock_sender_can_still_read_every_response` |

Deliberate break, reverted: an extra field in the webhook's 202 body made the OpenAPI
contract test fail.

## Hosted verification (Phase 7, 2026-12-20)

The API is `https://paxafe-tive-api.onrender.com`, with the worker on Render, private Postgres 16, and AWS SQS + DLQ in us-east-1, deployed from `main` `6eb5f4b`. `scripts/send_samples.py --base-url <hosted> --poll-timeout 90` ran with the hosted 478 and 999 keys on an empty database.
- All 14 runs settled and match the default-context table above: #1, 3, 4, 6, 7, 8, 11, 12 `processed`; #2, 9 `conflict`; #5, 13 `rejected`; #10 `rejected` as 478 and `processed` as 999.
- Webhook with an unknown key → `401`. Status without a key → `401`. 999 polling 478's #1 → `404`. 478 polling #1 → `processed`, 1 attempt, both parts `stored`, `metadata` filled (`probe_temperature` `"9.94"`).
- Afterwards the main queue and the DLQ held 0 visible and 0 in-flight messages.
- The API logs since the deploy contain only 12-character `key_prefix` values. No full key appears in any response body.

**DLQ redrive on real SQS (2026-12-20).** A tagged message with no `ingest_event_id` was sent straight to `paxafe-tive-ingest`. No database rows were involved.
- The hosted worker received it 5 times, exactly 60 s apart (21:57:00 to 22:01:00), each logged as "invalid queue message; leaving it for redrive".
- SQS then moved it to `paxafe-tive-ingest-dlq` (by 22:02:17), with the same MessageId and body and `DeadLetterQueueSourceArn` set to the main queue.
- Operator redrive (`start-message-move-task` from the DLQ) moved it back in about 6 s. The worker received it again at 22:02:39, with a fresh receive count. After 5 more receives it was back in the DLQ (22:07:54).
- The test message was then deleted by matching its tag. Both queues ended at 0 visible and 0 in-flight. A single "1 in-flight" reading right after the delete was SQS's approximate counter lagging; the next 4 reads over a minute were all 0.

Not run on the hosted stack: the worker's T5 path (`failed` after 5 receives of a real event), because it needs a deterministic crash; it is covered by integration tests. Queue-down recovery by the sweeper is also not run hosted.

## Phase 3 HTTP tests (implemented)

`tests/integration/test_api.py`: the real app (FastAPI TestClient) against the test
Postgres and the test SQS queue.

| Area | Verifies |
|---|---|
| Accepted | Sample 1 → `202` with exactly `{ingest_event_id, status: queued, status_url}`; the row is `queued` in the key's account, with the payload stored exactly; the test queue holds exactly that id. Payload `AccountId` 999 with a 478 key is stored under 478 and is `404` for 999. Any `Content-Type`. Exactly 64 KiB accepted; nesting of 64 accepted. Same data in another key order gives the same `payload_sha256` |
| Refused | 401 for missing, empty, unknown and revoked keys (checked before the body). 400 for empty, invalid, non-UTF-8, array, string, null, NaN, duplicate keys, NUL, unpaired surrogate, numbers outside `numeric`, nesting 65 and 30,000. 413 for 64 KiB + 1, and for a chunked body with no `Content-Length`. Nothing stored in each case |
| Failures | Queue down → `202 received`, polled as `received`. Database down → `503` on the webhook, status and health. Database failing at T1 → `503`, nothing stored, nothing sent. Worker claims before T2 → `202 queued`, row stays `processing` with 1 attempt |
| Status | Pending shape exactly; `404` for unknown, malformed and other-account ids (other-account identical to unknown); `401` without a valid key; grouped errors (including `processing`), outcomes, records written as exact numbers (`0.990`), conflicts listed for the loser |
| Logs | Keys never in responses, headers or logs; `key_prefix` logged; every `app.*` log line of a request carries its `X-Request-ID` |

Deliberate breaks, each caught:

| Break | Tests that failed |
|---|---|
| Status query ignores the account | 2 |
| Access log records the full key | 1 |
| Size checked only through `Content-Length` | 1 |
| No storable-text check | 3 |
| Sending to SQS before the T1 commit | 3 |

**Smoke test with the Phase 6 sender (2026-12-20).** The sender ran in a `node:22`
container against the API in Docker and was driven through its own routes. Results:
- 478 sends sample 1 → `202 queued`, and polling shows `queued`;
- 999 polls that event → `404`;
- the invalid-key profile → `401`;
- 999 sends sample 10 → `202`, and 999 can poll it;
- broken JSON → `400`, a 70 KB body → `413`, an array → `400`;
- with ElasticMQ stopped → `202 received`, the row stays `received` with 0 attempts, and
  the warning is logged.

No key appeared in any response or in the API container's logs.

## Phase 2 database tests (implemented)

All against the `paxafe_test` database, emptied and migrated once per run.

| Test | Verifies |
|---|---|
| `tests/integration/test_migrations.py` | Applies on an empty DB, creating exactly the expected tables; a re-run does nothing; an edited applied file later in the list stops an earlier pending one before it runs; a new file numbered below an applied one is refused; a failing migration leaves no table and no `schema_migrations` row; an edited or missing applied file is refused; badly named files are refused; autocommit required |
| `tests/integration/test_schema.py` | Valid rows stored exactly (coordinates unrounded); every px range and enum CHECK refuses a bad value; the largest accepted reading (10^15) fits each measurement column; a larger one errors instead of changing; `recorded_at` exact from 1970 to the last ms of year 9999 and not writable; one reading per natural key, per account; account-isolation foreign keys (reading → event, event → key, `receive_seq` copied correctly); outcome and JSON CHECKs; one conflict row per pair |
| `tests/integration/test_repo.py` | Keys: found by value, only the hash and prefix stored, revoked or unknown not found, the script prints a working key; T1 to T3 normal path; a late T2 can't undo a claim; redelivery counts attempts; finished events are never claimed or failed; failed then redriven; the trigger allows exactly the §9 edges (all 72 status pairs tried); `status_changed_at` moves only on a change; races: two claims both count, T2 vs T3 always ends `processing` (both orders observed); a stale attempt can't fail a newer one (fencing); every claim resets `processing_started_at` but not `status_changed_at`; payloads and errors round-trip through jsonb as exact Decimals (scale and every digit kept, also checked inside Postgres); NaN/Infinity refused before writing |

Deliberate breaks, each caught: removing a trigger edge (1 failure), dropping the
latitude CHECK (2), computing `recorded_at` with float division (1), and `mark_queued`
without its status condition (2). After the PR #2 review: default JSON reading (2),
default JSON writing (3), `mark_failed` without the attempt fence (1), checksums checked
one at a time (3).

## Phase 1 transformer tests (implemented)

| Test | Verifies |
|---|---|
| `test_transform_samples.py` | All 13 samples: exact px records (Decimal scale included), probe, shipment IDs, errors and warnings, typed out by hand; every record validates against both px schemas (as Decimals and as JSON); #1 equals the px schema examples (location except `street`) |
| `test_transform_identity.py` | `DeviceId` / `DeviceName` / `EntryTimeEpoch` / `AccountId` failures; seconds threshold; `EntryTimeUtc` cross-check; all identity errors reported together; non-object payloads |
| `test_transform_sensor.py` | Temperature as the core field; null vs invalid; coercion; optional-field nulling and ranges; accelerometer; probe fault codes |
| `test_transform_location.py` | Coordinate boundaries and failures; accuracy rounding + category; source mapping; battery, dBm, Wi-Fi, address, shipment extras |
| `test_transform_address.py` | ADR-017 parsing, including formats we refuse to guess |
| `test_transform_rounding.py` | Half away from zero, exact scale, negative zero, huge values |
| `test_transform_jsonio.py` | Exact decimals; NaN/Infinity and duplicate keys refused |
| `test_transform_models.py` | ADR-028: each pydantic output model equals its px JSON Schema (fields, nesting, nullability, types, enums, bounds); models refuse out-of-range, wrong-type, unknown and missing fields; `model_dump_json()` writes numbers and validates against the px schemas |
| `test_transform_payload.py` | ADR-028: every `TivePayload` field (nested too) exists in the Tive schema; every field the Tive schema requires is read; only identity problems fail validation; the model is frozen; values are kept exact (rounding happens in the records); `Field` bounds are checked on the exact value and reported as `out_of_range` |
| `test_transform_purity.py` | No infrastructure imports (AST + fresh interpreter); input never mutated; output records frozen and don't alias input; repeat runs identical; 1,500 seeded random mutations never crash and every produced record validates |

## Phase 0 smoke tests (implemented)

| Test | Verifies |
|---|---|
| `tests/unit/test_config.py` | Settings load from env and `.env`; missing required vars give one error naming each; URL validation (scheme, host, database name, `<endpoint>/<account>/<queue>` shape, bare endpoint); secrets hidden from `repr`; `.env.example` complete and valid |
| `tests/unit/test_fixtures.py` | Fixtures match `SHA256SUMS`; 13 samples load; the schemas are valid Draft-07; each schema's own example validates |
| `tests/unit/test_integration_safety.py` | Integration targets must be loopback hosts and the `paxafe_test` DB, checked as psycopg parses the URL (query overrides like `?host=`, host lists, socket paths and `PGHOSTADDR`/`PGSERVICE` refused) and again after connecting; remote/RDS/Render/lookalike/userinfo-trick URLs rejected; real `DATABASE_URL`/`AWS_*` in the environment ignored; boto3 client resolves to the local endpoint with dummy credentials |
| `tests/integration/test_postgres.py` | Postgres 16 via the pool; connected to `paxafe_test`; `gen_random_uuid()`; separate sessions; rollback leaves no trace |
| `tests/integration/test_sqs.py` | Dev and test queues + DLQs exist with visibility 60 s and redrive limit = `SQS_MAX_RECEIVES` = `.env.example`; **control**: an undeleted message reappears after its visibility timeout (receive count 2); **deletion**: same timing plus `DeleteMessage` → nothing reappears, queue empty; message moves to the DLQ after max receives |
