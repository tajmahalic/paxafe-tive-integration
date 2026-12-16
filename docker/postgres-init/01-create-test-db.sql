-- Runs once, on first start of an empty data volume.
-- Integration tests use their own database so they never touch development data.
CREATE DATABASE paxafe_test;
