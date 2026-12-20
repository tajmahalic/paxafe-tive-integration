ALTER TABLE ingest_events
  ADD COLUMN probe_temperature numeric(19, 2),
  ADD COLUMN shipment_id text,
  ADD COLUMN public_shipment_id text;

CREATE INDEX ingest_events_processing_started_idx ON ingest_events (processing_started_at)
  WHERE status = 'processing';
