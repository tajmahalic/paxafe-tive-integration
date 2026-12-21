# Requirements traceability

Every requirement in the exercise brief, where it is implemented, how it is tested, and how
it was verified. "CI" means the test runs in GitHub Actions (`make check`) on every push.
"Hosted" means it was checked against the deployed stack. Sender items refer to the
[mock sender repo](https://github.com/tajmahalic/paxafe-mock-sender).

## Part 1: Integration API

| Requirement | Implementation | Tests | Verified |
|---|---|---|---|
| Receive Tive payloads at `POST /api/webhook/tive` | `app/api/webhook.py` | `tests/integration/test_api.py`, `test_api_contracts.py`, `test_pipeline.py` | CI; hosted (all 13 samples) |
| Validate incoming data | Body: size, JSON object, storable (`webhook.py`). Contents: `app/transform/payload.py` decides per field whether a bad value rejects the message, invalidates one record, or is nulled with a warning (ADR-010, ADR-026) | `test_transform_payload.py`, `test_transform_identity.py`, `test_transform_sensor.py`, `test_transform_location.py`, `test_api.py` (400/413) | CI |
| Transform to the PAXAFE sensor format | `app/transform/sensor.py`, `models.py::SensorRecord` | `test_transform_sensor.py`, `test_transform_rounding.py`, `test_transform_models.py` (model = supplied px schema), `test_transform_samples.py` (every output validated against `px-sensor-schema.json`) | CI |
| Transform to the PAXAFE location format | `app/transform/location.py`, `address.py`, `models.py::LocationRecord` | `test_transform_location.py`, `test_transform_address.py`, `test_transform_models.py`, `test_transform_samples.py` (against `px-location-schema.json`) | CI |
| Persist to a database (own schema) | `migrations/001_init.sql`, `app/db/repo.py`, `app/db/processing.py` | `test_schema.py`, `test_repo.py`, `test_migrations.py`, `test_worker.py` | CI; hosted |
| API key authentication | `app/api/auth.py`; keys stored as SHA-256 (`app/api_keys.py`) | `test_api.py` (missing or unknown key → 401; keys never logged), `test_repo.py` (revoked keys are not found), `test_api_contracts.py` | CI; hosted (401 checks) |
| Document sync/async and edge-case choices | README, `docs/ARCHITECTURE.md`, `docs/DECISIONS.md` (ADR-001 to ADR-032) | — | Review |

## Requirements for both apps

| Requirement | Implementation | Verified |
|---|---|---|
| Both apps deployed, public, working end to end | API: Render (`render.yaml`); queue: AWS SQS (`deploy/sqs.yaml`); sender: Vercel | Hosted: samples sent through the sender and through `scripts/send_samples.py` (TEST_MATRIX "Hosted verification") |
| A database locally and in the deployment | Postgres 16 in Docker Compose (`make up`); Render Postgres 16 | CI (integration tests); hosted |
| Tests for transformation logic | `tests/unit/test_transform_*.py` (expected values written by hand from the supplied schemas, never derived from the code) | CI |
| README with setup instructions | `README.md` here and in the sender repo | Clean-setup run from the README |

## Part 2: Mock Tive Sender (sender repo)

| Requirement | Implementation | Tests | Verified |
|---|---|---|---|
| Generate payloads based on the Tive schema | `src/lib/generate/` (route simulation, 14 fault kinds, seeded) and Sample mode (the 13 supplied payloads as exact text) | `tests/generate.test.ts` (clean readings validate against `tive-incoming-schema.json`), `tests/samples.test.ts` | CI (GitHub Actions: `npm run check`, `check:bundle`); hosted |
| Send them to the Integration API | `src/lib/server/apiClient.ts` behind the sender's own routes; keys stay on the server | `tests/server/apiClient.test.ts`, `tests/routes.test.ts`, `npm run check:bundle` (no secret in the browser) | CI; hosted |
| Display the results | `src/app/components/` (webhook response, polled status, outcomes, errors, warnings, records, conflicts) | `tests/poll.test.ts` (polling), `tests/contract.test.ts` (response parsing); no UI component tests | UI checked by hand on the hosted demo |

## Focus areas

| Area | How it is met | Evidence |
|---|---|---|
| Transformation accuracy | Field-by-field mapping, px rounding half away from zero on exact decimals, outputs validated against the supplied px schemas | `test_transform_*`, TEST_MATRIX "L1" |
| All supplied samples | Expected status and per-record outcome for all 13 written by hand, with reasons | TEST_MATRIX "L2"; `test_transform_samples.py`, `test_worker.py::test_samples_and_metadata`, `test_pipeline.py`; hosted run: 14/14 matched |
| Authentication and account isolation | Key decides the account; tenant-scoped natural keys `(account_id, provider, device_imei, timestamp_ms)`; composite foreign keys; cross-account `404` | `test_api.py`, `test_concurrency.py` and `test_worker_processes.py` (same device and time in two accounts; added by PR #7) |
| Exact numeric precision | Decimal parsing, jsonb/numeric storage, exact JSON writer; no floats anywhere | `test_transform_jsonio.py`, `test_repo.py` (jsonb round trip), `test_api_contracts.py` (digit-for-digit vs stored rows) |
| Idempotency, duplicates, conflicts | Natural-key unique constraints; earliest-received wins; `reading_conflicts` | `test_worker.py` (all permutations), `test_concurrency.py`, `test_worker_processes.py` |
| Partial processing, malformed input | Sensor and location validated independently (`partial`); 400 for non-JSON/non-object/unstorable; 413 for size | `test_transform_*`, `test_api.py`, TEST_MATRIX "Edge cases" |
| Durable ingestion, queue failures, retries, crashes | Commit before `202`; `received` fallback + sweeper; redelivery; fencing by `attempts`; DLQ after 5 receives | `test_api.py` (queue down/slow), `test_worker.py`, `test_sqs.py`, `test_concurrency.py`, `test_worker_processes.py` (SIGKILL before commit); hosted DLQ redrive |
| Sender generation and result display | See Part 2 | Sender tests; hosted |
| Local and hosted end to end | `make pipeline-up`; Render + Vercel | `test_pipeline.py` (HTTP → SQS → worker process); hosted runs |

## Submission items

| Item | Status |
|---|---|
| Two GitHub repos | `tajmahalic/paxafe-tive-integration`, `tajmahalic/paxafe-mock-sender` |
| Deployed URLs | API https://paxafe-tive-api.onrender.com (Swagger `/docs`); sender https://paxafe-mock-sender.vercel.app |
| Test API key | Dedicated reviewer keys for accounts 478 and 999, sent with the submission (never committed) |
| Assumptions | README "Transformation rules and assumptions"; every assumption labelled in `docs/DECISIONS.md` |
