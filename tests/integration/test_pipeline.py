"""Exercise the actual HTTP server and worker against Compose Postgres and ElasticMQ."""

import os
import socket
import subprocess
import sys
from contextlib import contextmanager
from decimal import Decimal
from time import monotonic, sleep
from uuid import UUID

import httpx

from app.db import repo
from app.db.jsonb import exact_dumps
from app.transform import loads
from tests.conftest import FIXTURES

EXPECTED = (
    "processed",
    "conflict",
    "processed",
    "processed",
    "rejected",
    "processed",
    "processed",
    "processed",
    "conflict",
    "rejected",
    "processed",
    "processed",
    "rejected",
    "processed",
)
TERMINAL = {*EXPECTED, "partial", "duplicate", "failed"}


@contextmanager
def process(tmp_path, name, args, env, *, pass_fds=()):
    path = tmp_path / f"{name}.log"
    with path.open("wb") as output:
        child = subprocess.Popen(  # noqa: S603 - fixed Python modules, no shell
            [sys.executable, "-m", *args],
            env=env,
            pass_fds=pass_fds,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            yield child
        except Exception as exc:
            exc.add_note(f"{name} output:\n{path.read_text()}")
            raise
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def wait_for_server(client, api):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        assert api.poll() is None
        try:
            if client.get("/health", timeout=0.5).status_code == 200:
                return
        except httpx.TransportError:
            pass
        sleep(0.05)
    raise AssertionError("HTTP server did not become healthy")


def submit(client, worker, payload, key):
    headers = {"x-api-key": key, "content-type": "application/json"}
    created = client.post("/api/webhook/tive", content=exact_dumps(payload), headers=headers)
    assert created.status_code == 202, created.text
    accepted = created.json()
    assert accepted["status_url"] == f"/api/ingestions/{UUID(accepted['ingest_event_id'])}"
    deadline = monotonic() + 10
    while monotonic() < deadline:
        assert worker.poll() is None
        response = client.get(accepted["status_url"], headers=headers)
        assert response.status_code == 200, response.text
        result = loads(response.content)
        if result["status"] in TERMINAL:
            return result
        sleep(0.05)
    raise AssertionError(f"event did not settle: {accepted['ingest_event_id']}")


def test_full_pipeline_and_sigterm(db, migrated_url, settings, sqs, test_queues, tmp_path):
    keys = {}
    for account in (478, 999):
        repo.ensure_account(db, account, f"Sample account {account}")
        keys[account] = repo.create_api_key(db, account, "pipeline test")[0]
    env = {
        **os.environ,
        "DATABASE_URL": migrated_url,
        "SQS_QUEUE_URL": test_queues["queue"],
        "SQS_DLQ_URL": test_queues["dlq"],
        "AWS_ENDPOINT_URL": settings.aws_endpoint_url,
        "AWS_REGION": settings.aws_region,
        "AWS_ACCESS_KEY_ID": settings.aws_access_key_id.get_secret_value(),
        "AWS_SECRET_ACCESS_KEY": settings.aws_secret_access_key.get_secret_value(),
    }
    samples = loads((FIXTURES / "sample-tive-payloads.json").read_bytes())["payloads"]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with (
            process(
                tmp_path,
                "api",
                ("uvicorn", "--factory", "app.api.main:create_app", "--fd", str(listener.fileno())),
                env,
                pass_fds=(listener.fileno(),),
            ) as api,
            process(tmp_path, "worker", ("app.worker.main",), env) as worker,
            httpx.Client(
                base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False
            ) as client,
        ):
            wait_for_server(client, api)
            ids = []
            for index, (sample, account) in enumerate(
                [(sample, 478) for sample in samples] + [(samples[9], 999)]
            ):
                result = submit(client, worker, sample["payload"], keys[account])
                assert result["status"] == EXPECTED[index], (index + 1, result)
                ids.append(UUID(result["ingest_event_id"]))
                if index == 0:
                    assert result["sensor"]["temperature"] == Decimal("10.08")
                    assert result["location"]["latitude"] == Decimal("40.810562")
                    assert result["metadata"]["probe_temperature"] == "9.94"
                if index == 1:
                    assert result["outcomes"] == {"sensor": "conflict", "location": "invalid"}
                    assert result["conflicts"][0]["kept_ingest_event_id"] == str(ids[0])
                if index == 9:
                    assert result["errors"]["identity"][0]["code"] == "account_mismatch"
            assert (
                client.get(
                    f"/api/ingestions/{ids[-1]}", headers={"x-api-key": keys[478]}
                ).status_code
                == 404
            )

            # Let the worker acknowledge the last committed event before stopping it.
            deadline = monotonic() + 5
            while monotonic() < deadline:
                attrs = sqs.get_queue_attributes(
                    QueueUrl=test_queues["queue"],
                    AttributeNames=[
                        "ApproximateNumberOfMessages",
                        "ApproximateNumberOfMessagesNotVisible",
                    ],
                )["Attributes"]
                if all(value == "0" for value in attrs.values()):
                    break
                sleep(0.05)
            else:
                raise AssertionError("worker did not acknowledge the last message")

            worker.terminate()  # SIGTERM while the consumer may be long-polling.
            assert worker.wait(timeout=30) == 0

    assert db.execute("SELECT count(*) FROM ingest_events").fetchone() == (14,)
    assert db.execute(
        "SELECT temperature, probe_temperature FROM sensor_readings "
        "WHERE source_ingest_event_id = %s",
        (ids[0],),
    ).fetchone() == (Decimal("10.08"), Decimal("9.94"))
    assert db.execute(
        "SELECT latitude FROM location_readings WHERE source_ingest_event_id = %s", (ids[0],)
    ).fetchone() == (Decimal("40.810562"),)
    assert db.execute(
        "SELECT account_id, temperature FROM sensor_readings WHERE source_ingest_event_id = %s",
        (ids[-1],),
    ).fetchone() == (999, Decimal("6.13"))
