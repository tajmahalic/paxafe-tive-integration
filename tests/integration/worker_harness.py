"""The real worker process, paused inside T4 so a test can interleave two processes.

Run as `python -m tests.integration.worker_harness` with the same environment as the
worker. It runs `app.worker.main.main()` unchanged, except that `processing.complete`
reports on stdout and then waits for one line on stdin before returning:

  stdout  start <event_id> <attempts> <backend_pid> <receipt_handle>   (T4 is about to run)
  stdout  ready <event_id> <0|1>                                       (T4 ran, not committed)
  stdin   commit                                                       (return, so it commits)

Any other line, or end of input, raises inside the transaction, so it rolls back. Killing
the process while it waits is a worker crash between T4 and COMMIT. Logs go to stderr.

The long poll is shortened from 20 s to 1 s so SIGTERM stops a harness quickly. A killed
process mid long poll would leave its receive request open in ElasticMQ, which would hand
the next test's message to a dead connection; stopping cleanly avoids that.
"""

import sys

from app.db import processing
from app.worker import main as worker

_complete = processing.complete
_handle_message = worker.handle_message
_receipt = {}


def _say(line: str) -> None:
    print(line, flush=True)


def handle_message(pool, sqs, queue_url, message, max_receives):
    _receipt["current"] = message["ReceiptHandle"]
    return _handle_message(pool, sqs, queue_url, message, max_receives)


def complete(conn, event, result):
    _say(f"start {event.id} {event.attempts} {conn.info.backend_pid} {_receipt['current']}")
    done = _complete(conn, event, result)
    _say(f"ready {event.id} {int(done)}")
    if sys.stdin.readline().strip() != "commit":
        raise RuntimeError("harness told to roll back")
    return done


processing.complete = complete
worker.RECEIVE_WAIT_SECONDS = 1
worker.handle_message = handle_message

if __name__ == "__main__":
    worker.main()
