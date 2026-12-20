"""Submit the supplied Tive samples and wait for each ingestion to settle."""

import argparse
import os
import sys
from getpass import getpass
from pathlib import Path
from time import monotonic, sleep
from uuid import UUID

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.jsonb import exact_dumps
from app.transform import loads

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "supplied"
TERMINAL = {"processed", "partial", "duplicate", "conflict", "rejected", "failed"}


def submit(client, payload, key, poll_timeout):
    headers = {"x-api-key": key}
    response = client.post(
        "/api/webhook/tive",
        content=exact_dumps(payload),
        headers={**headers, "content-type": "application/json"},
    )
    response.raise_for_status()
    if response.status_code != 202:
        raise ValueError(f"expected HTTP 202, got {response.status_code}")
    event_id = UUID(response.json()["ingest_event_id"])
    deadline = monotonic() + poll_timeout
    while (remaining := deadline - monotonic()) > 0:
        response = client.get(
            f"/api/ingestions/{event_id}", headers=headers, timeout=min(10, remaining)
        )
        response.raise_for_status()
        status = response.json()["status"]
        if status in TERMINAL:
            return event_id, status
        sleep(min(0.25, max(0, deadline - monotonic())))
    raise ValueError(f"ingestion {event_id} did not settle within {poll_timeout:g}s")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--poll-timeout", type=float, default=30)
    args = parser.parse_args(argv)
    if not 0 < args.poll_timeout < float("inf"):
        parser.error("--poll-timeout must be a positive finite number")
    keys = {
        account: os.environ.get(f"PAXAFE_API_KEY_{account}")
        or getpass(f"Account {account} API key: ")
        for account in (478, 999)
    }
    samples = loads((FIXTURES / "sample-tive-payloads.json").read_bytes())["payloads"]
    failed = False
    with httpx.Client(base_url=args.base_url, timeout=10, trust_env=False) as client:
        runs = [(index, 478) for index in range(len(samples))] + [(9, 999)]
        for index, account in runs:
            label = f"#{index + 1:02} account {account} {samples[index]['name']}"
            try:
                event_id, status = submit(
                    client, samples[index]["payload"], keys[account], args.poll_timeout
                )
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                print(f"{label}  error  {exc}", file=sys.stderr)
                failed = True
                continue
            print(f"{label}  {status}  {event_id}")
            failed |= status == "failed"
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
