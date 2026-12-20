"""Database access. Importing this package makes every psycopg jsonb read and write exact
(Decimals kept, never floats): see app/db/jsonb.py."""

from psycopg.types.json import set_json_dumps, set_json_loads

from app.db.jsonb import exact_dumps, exact_loads

set_json_dumps(exact_dumps)
set_json_loads(exact_loads)
