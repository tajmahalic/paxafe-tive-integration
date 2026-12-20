-- 001_init: the whole schema for the Integration API.
--
-- Started from the Notion "Database Schema" page, with the changes listed in
-- ARCHITECTURE §6 and ADR-029. Rules that the transformer already enforces are repeated
-- here as CHECK constraints, so a bug in the code cannot store an invalid row.
--
-- Column sizes follow what the transformer can accept (app/transform/rules.py):
--   * every measurement is at most 10^15 in size (MAX_ABS_READING), so rounded values are
--     numeric(19, places): 16 digits before the point, then the px precision;
--   * coordinates are kept exact, so they are numeric with no fixed scale;
--   * whole numbers that come from the payload (accuracy, Wi-Fi count) are bigint;
--   * timestamps are at most year 9999 (MAX_TIMESTAMP_MS), which Postgres can represent.

-- Milliseconds since 1970 UTC as a timestamptz, exactly. The obvious
-- to_timestamp(ms / 1000.0) goes through a float and is off by microseconds near year
-- 9999; whole seconds plus leftover milliseconds keeps every step exact.
CREATE FUNCTION ms_to_timestamptz(ms bigint) RETURNS timestamptz
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN ('epoch'::timestamp + (ms / 1000) * interval '1 second'
                           + (ms % 1000) * interval '1 millisecond') AT TIME ZONE 'UTC';

-- ---------------------------------------------------------------------------
-- Tenants and API keys
-- ---------------------------------------------------------------------------

CREATE TABLE accounts (
  account_id  integer PRIMARY KEY CHECK (account_id >= 0),   -- Tive AccountId
  name        text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id    integer NOT NULL REFERENCES accounts (account_id),
  name          text NOT NULL,                     -- e.g. 'tive-prod', 'reviewer'
  key_prefix    text NOT NULL,                     -- start of the key, safe to log
  key_hash      bytea NOT NULL UNIQUE CHECK (octet_length(key_hash) = 32),  -- sha256
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_used_at  timestamptz,
  revoked_at    timestamptz,
  UNIQUE (account_id, id)                          -- target of the composite FK below
);

-- ---------------------------------------------------------------------------
-- One row per received webhook message (raw payload first, always)
-- ---------------------------------------------------------------------------

CREATE TABLE ingest_events (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  -- Arrival order: unique and gap-tolerant; "earliest received" means lowest (ADR-009).
  receive_seq            bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
  account_id             integer NOT NULL REFERENCES accounts (account_id),
  api_key_id             uuid NOT NULL,
  received_at            timestamptz NOT NULL DEFAULT now(),
  payload                jsonb NOT NULL,
  payload_sha256         bytea NOT NULL CHECK (octet_length(payload_sha256) = 32),

  status                 text NOT NULL DEFAULT 'received' CHECK (status IN (
                           'received', 'queued', 'processing', 'processed', 'partial',
                           'duplicate', 'conflict', 'rejected', 'failed')),
  status_changed_at      timestamptz NOT NULL DEFAULT now(),  -- kept by a trigger
  attempts               integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  enqueued_at            timestamptz,
  processing_started_at  timestamptz,
  processed_at           timestamptz,

  -- Set when processed. NULL = not evaluated (the event was rejected, or not processed yet).
  provider               text CHECK (provider IN
                           ('Paxafe', 'Tive', 'TagnTrac', 'Others', 'Elpro', 'kn', 'peli', 'tempmate')),
  device_imei            text CHECK (device_imei ~ '^[0-9]{15}$'),
  timestamp_ms           bigint CHECK (timestamp_ms BETWEEN 0 AND 253402300799999),
  sensor_outcome         text CHECK (sensor_outcome   IN ('stored', 'duplicate', 'conflict', 'invalid')),
  location_outcome       text CHECK (location_outcome IN ('stored', 'duplicate', 'conflict', 'invalid')),
  sensor_data            jsonb,   -- this event's own normalized part; NULL if invalid
  location_data          jsonb,
  errors                 jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(errors) = 'array'),
  warnings               jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(warnings) = 'array'),

  -- The key must belong to the same account as the event.
  FOREIGN KEY (account_id, api_key_id) REFERENCES api_keys (account_id, id),
  UNIQUE (account_id, id),                         -- target of reading_conflicts' FKs
  -- Target of the readings' source FK: the source event is in the same account and its
  -- receive_seq is copied correctly.
  UNIQUE (account_id, id, receive_seq)
);

-- Sweeper: saved but never confirmed on SQS, or stranded mid-pipeline.
CREATE INDEX ingest_events_sweep_idx ON ingest_events (status, status_changed_at)
  WHERE status IN ('received', 'queued', 'processing');
-- Status lookups and account history.
CREATE INDEX ingest_events_account_received_idx ON ingest_events (account_id, received_at DESC);
-- Every event that shares a reading's natural key (reconciliation, ARCHITECTURE §10).
CREATE INDEX ingest_events_natural_key_idx
  ON ingest_events (account_id, provider, device_imei, timestamp_ms);

-- ---------------------------------------------------------------------------
-- Status transitions: only the moves in the state machine (ARCHITECTURE §9)
-- ---------------------------------------------------------------------------
-- The application changes status with conditional UPDATEs (app/db/repo.py). This trigger
-- is the backstop: any other change of status raises, whoever makes it. It also keeps
-- status_changed_at, so no caller can forget to.

CREATE FUNCTION ingest_events_check_transition() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    IF (OLD.status, NEW.status) NOT IN (
      ('received',   'queued'),      -- T2: enqueue confirmed
      ('received',   'processing'),  -- T3: worker got the message before T2
      ('queued',     'processing'),  -- T3: claim
      ('failed',     'processing'),  -- T3: after an operator DLQ redrive
      ('processing', 'queued'),      -- sweeper: stranded, re-enqueued
      ('queued',     'failed'),      -- sweeper: stranded, attempts exhausted
      ('processing', 'failed'),      -- T5, or sweeper
      ('processing', 'processed'),   -- T4
      ('processing', 'partial'),
      ('processing', 'duplicate'),
      ('processing', 'conflict'),
      ('processing', 'rejected'),
      ('processed',  'duplicate'),   -- reconciliation (ARCHITECTURE §10)
      ('processed',  'conflict'),
      ('duplicate',  'processed'),
      ('duplicate',  'conflict'),
      ('conflict',   'processed'),
      ('conflict',   'duplicate'),
      ('partial',    'conflict'),
      ('conflict',   'partial')
    ) THEN
      RAISE EXCEPTION 'ingest_events %: status change % -> % is not allowed',
        OLD.id, OLD.status, NEW.status
        USING ERRCODE = 'check_violation';
    END IF;
    NEW.status_changed_at := now();
  END IF;
  RETURN NEW;
END;
$$;

CREATE TRIGGER ingest_events_check_transition
  BEFORE UPDATE OF status ON ingest_events
  FOR EACH ROW EXECUTE FUNCTION ingest_events_check_transition();

-- ---------------------------------------------------------------------------
-- Stored readings, in PAXAFE format (one per natural key and part)
-- ---------------------------------------------------------------------------

CREATE TABLE sensor_readings (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  account_id              integer NOT NULL REFERENCES accounts (account_id),
  -- The event this reading's data came from: always the earliest received (ADR-009).
  source_ingest_event_id  uuid NOT NULL,
  source_receive_seq      bigint NOT NULL,

  provider                text NOT NULL CHECK (provider IN
                            ('Paxafe', 'Tive', 'TagnTrac', 'Others', 'Elpro', 'kn', 'peli', 'tempmate')),
  type                    text NOT NULL CHECK (type IN ('Passive', 'Active', 'ELD', 'AIS', 'ADS')),
  device_id               text NOT NULL,
  device_imei             text NOT NULL CHECK (device_imei ~ '^[0-9]{15}$'),
  timestamp_ms            bigint NOT NULL CHECK (timestamp_ms BETWEEN 0 AND 253402300799999),
  recorded_at             timestamptz GENERATED ALWAYS AS
                            (ms_to_timestamptz(timestamp_ms)) STORED,

  temperature             numeric(19, 2),          -- °C
  humidity                numeric(19, 1) CHECK (humidity BETWEEN 0 AND 100),
  light_level             numeric(19, 1) CHECK (light_level >= 0),
  accel_x                 numeric(19, 3),          -- g
  accel_y                 numeric(19, 3),
  accel_z                 numeric(19, 3),
  accel_magnitude         numeric(19, 3),
  tilt                    jsonb,                   -- always NULL from Tive
  box_open                boolean,                 -- always NULL from Tive
  probe_temperature       numeric(19, 2),          -- our own column, not in the px schema

  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT sensor_readings_natural_key UNIQUE (account_id, provider, device_imei, timestamp_ms),
  FOREIGN KEY (account_id, source_ingest_event_id, source_receive_seq)
    REFERENCES ingest_events (account_id, id, receive_seq)
);

CREATE TABLE location_readings (
  id                          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  account_id                  integer NOT NULL REFERENCES accounts (account_id),
  source_ingest_event_id      uuid NOT NULL,
  source_receive_seq          bigint NOT NULL,

  provider                    text NOT NULL CHECK (provider IN
                                ('Paxafe', 'Tive', 'TagnTrac', 'Others', 'Elpro', 'kn', 'peli', 'tempmate')),
  type                        text NOT NULL CHECK (type IN ('Passive', 'Active', 'ELD', 'AIS', 'ADS')),
  device_id                   text NOT NULL,
  device_imei                 text NOT NULL CHECK (device_imei ~ '^[0-9]{15}$'),
  timestamp_ms                bigint NOT NULL CHECK (timestamp_ms BETWEEN 0 AND 253402300799999),
  recorded_at                 timestamptz GENERATED ALWAYS AS
                                (ms_to_timestamptz(timestamp_ms)) STORED,

  latitude                    numeric NOT NULL CHECK (latitude  BETWEEN -90  AND 90),   -- exact
  longitude                   numeric NOT NULL CHECK (longitude BETWEEN -180 AND 180),  -- exact
  altitude                    numeric(19, 2),      -- always NULL from Tive
  location_accuracy           bigint CHECK (location_accuracy >= 0),                    -- metres
  location_accuracy_category  text CHECK (location_accuracy_category IN ('High', 'Medium', 'Low')),
  location_source             text CHECK (location_source IN ('GPS', 'WiFi', 'Cellular')),
  address_street              text,
  address_locality            text,
  address_state               text,
  address_country             text,
  address_postal_code         text,
  address_full                text,
  battery_level               smallint CHECK (battery_level BETWEEN 0 AND 100),
  cellular_dbm                numeric(19, 2) CHECK (cellular_dbm BETWEEN -150 AND -50),
  cellular_network_type       text,
  cellular_operator           text,
  wifi_access_points          bigint CHECK (wifi_access_points >= 0),
  shipment_id                 text,                -- our own column, not in the px schema
  public_shipment_id          text,                -- our own column, not in the px schema

  created_at                  timestamptz NOT NULL DEFAULT now(),
  updated_at                  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT location_readings_natural_key UNIQUE (account_id, provider, device_imei, timestamp_ms),
  FOREIGN KEY (account_id, source_ingest_event_id, source_receive_seq)
    REFERENCES ingest_events (account_id, id, receive_seq)
);

CREATE INDEX location_readings_shipment_idx
  ON location_readings (account_id, shipment_id, timestamp_ms) WHERE shipment_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Audit log: same natural key, different data (append-only)
-- ---------------------------------------------------------------------------

CREATE TABLE reading_conflicts (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  part                    text NOT NULL CHECK (part IN ('sensor', 'location')),
  account_id              integer NOT NULL REFERENCES accounts (account_id),
  provider                text NOT NULL,
  device_imei             text NOT NULL,
  timestamp_ms            bigint NOT NULL,
  kept_ingest_event_id    uuid NOT NULL,
  losing_ingest_event_id  uuid NOT NULL,
  differences             jsonb NOT NULL,          -- {"temperature": ["10.08", "10.00"], ...}
  detected_at             timestamptz NOT NULL DEFAULT now(),
  CHECK (kept_ingest_event_id <> losing_ingest_event_id),
  -- One row per (winner, loser) pair, however often reconciliation runs.
  UNIQUE (part, kept_ingest_event_id, losing_ingest_event_id),
  FOREIGN KEY (account_id, kept_ingest_event_id) REFERENCES ingest_events (account_id, id),
  FOREIGN KEY (account_id, losing_ingest_event_id) REFERENCES ingest_events (account_id, id)
);
CREATE INDEX reading_conflicts_key_idx
  ON reading_conflicts (account_id, provider, device_imei, timestamp_ms);
