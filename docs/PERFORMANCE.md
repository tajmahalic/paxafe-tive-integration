# Performance: webhook throughput on the hosted stack

Date: 2026-12-20. Question: why does hosted webhook ingestion top out at about 16–18
requests per second, and what would raise it?

## Answer

**The API's CPU allocation is the limit.** Render's free plan gives the API container
0.15 CPU, enforced as a Linux CFS quota of 15 ms of CPU per 100 ms period. Under load the
API used all of it, and requests then spent most of their time frozen, waiting for the next
period rather than doing work. The evidence:

1. **Hosted:** API CPU sat at its 0.15 limit for every run at concurrency 10 or more.
   Throughput stayed flat at about 15–17 req/s from concurrency 10 to 100, while latency
   grew in proportion to concurrency (Little's law: 20/1.30 s ≈ 15, 100/6.18 s ≈ 16).
2. **Local, same image, only the API's CPU cap changed:** at 0.15 CPU it plateaued at
   about 9 req/s, throttled in 90% of CFS periods. At 0.5 CPU (Starter's allocation) the
   same workload ran at about 100 req/s.
3. **Per-stage timings:** at 0.15 CPU, every stage that runs Python, including trivial
   ones like reading a 1 KB body, shows waits in steps of about 100 ms. That is the CFS
   period. At 0.5 CPU the same stages take a few milliseconds.

Postgres (free, 0.1 CPU) also hit its limit in bursts, and it serves the worker too, so it
is the likely next constraint. The worker is a separate ceiling of about 15 events/s for
end-to-end processing (see below). Neither of these limits webhook acceptance today.

**What this rests on.** Hosted SQS publish latency and Postgres lock statistics were not
measured. That SQS and Postgres locks are not the limit is inferred: there were no enqueue
failures, the `received` fallbacks coincided with CPU starvation, and locally the plateau
moved with the API's CPU cap alone while Postgres and the queue stayed the same. A hosted
run with the (now deployed) stage timings and `pg_stat_activity` / `pg_locks` sampling
would confirm it.

## 1. Throughput and latency versus concurrency (hosted)

Setup: API on the free plan (0.15 CPU, 512 MB), worker on Starter (0.5 CPU, one
instance), Postgres free (0.1 CPU), SQS standard queue, all in Virginia / us-east-1. Load
was generated from one Mac over the internet. Each event used a fresh device id; payloads
came from the sender's generator. The API was warmed up first, and each run waited for
every event to settle, plus 45 s, before the next one began. Status polling began only
after a run's sends had finished, so these send rates are submission-only by design.

| Concurrency | Events | Accepted req/s | HTTP p50 | p95 | p99 | Errors | End-to-end p50 / p95 | Queue drain after last send | Worker events/s |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 120 | 9.7 | 86 ms | 198 ms | 289 ms | 0 | 16 / 42 ms | 15 ms | 9.8 |
| 5 | 500 | **19.9** | 243 ms | 403 ms | 636 ms | 0 | 2.7 / 10.3 s | 7.0 s | 15.7 |
| 10 | 1,000 | 17.0 | 578 ms | 871 ms | 1,047 ms | 0 | 7.5 / 17.4 s | 11.7 s | 14.3 |
| 20 | 1,000 | 15.2 | 1,298 ms | 1,658 ms | 1,937 ms | 0 | 1.4 / 4.5 s | 1.2 s | 15.0 |
| 50 | 1,000 | 15.9 | 3,106 ms | 3,666 ms | 4,522 ms | 0 | 0.7 / 7.5 s | 5.3 s | 14.7 |
| 100 | 1,000 | 15.7 | 6,183 ms | 7,612 ms | 10,120 ms | 0 | 2.4 / 9.4 s | 3.2 s | 15.2 |

"End-to-end" runs from the API's `received_at` to the worker's last status change.
Timeouts: none on the client. Every request finished inside the sender's 10 s budget
except a few at concurrency 100 (max 10.8 s). Peak SQS depth, sampled every 2 s, was 213
visible messages, during the concurrency-5 run.

**Degraded acknowledgements at concurrency 100.** From 23:40:25 to 23:41:23 the API logged
`enqueue budget exhausted; returning received` at about 16 per second, roughly its whole
request rate, so most of that run's 1,000 responses said `received` rather than `queued`.
That is an estimate: log pages were sampled, and the database cannot be queried from
outside. The cause: the 2 s post-commit enqueue budget ran out while publish and T2 were
starved of CPU. This is the designed fallback (ARCHITECTURE §8). The abandoned publish
threads still finished, so every event was processed within 12 s, well before the
sweeper's 2-minute pickup; none were lost. No such warnings were logged at concurrency 1–50.
Under CPU starvation, then, the API keeps accepting events durably, but it stops
confirming the queue handoff in its response.

Reading the table:
- Throughput peaks at concurrency 5 and then falls slightly. Once the CPU quota is used
  up, more concurrent requests only add queueing and context switching.
- At concurrency 1, latency is mostly network: connect plus TLS takes about 40 ms from
  the load generator, so about 45 ms is server time (an inference, not measured
  server-side).
- At concurrency 5 and 10 the API accepted events faster than one worker drained them
  (about 15/s), so a backlog of up to 213 built up and end-to-end latency rose to
  10–17 s at p95. From concurrency 20 up, the API had slowed to the worker's pace, so the
  backlog stayed small.

## 2. Resource utilisation (hosted, Render metrics, 30 s max)

| Resource | Limit | During runs at concurrency ≥ 10 | Interpretation |
|---|---|---|---|
| API CPU | 0.15 | 0.14–0.15 (pinned) | saturated |
| API memory | 512 MB | 100–123 MB | ample headroom |
| Postgres CPU | 0.1 | 0.05–0.10, hits 0.10 in bursts | near saturation; shared with the worker |
| Postgres connections | none set (free plan) | steady 12–13 (API pool 10 + worker) | the API pool was fully open |
| Worker CPU | 0.5 | ≤ 0.12 | not CPU-bound; waits on I/O |

The free API used at most 0.15 CPU while accepting about 16 req/s, so it spends about
9 ms of CPU per accepted webhook at most (an upper bound that includes health checks and
logging).

## 3. Per-stage timings

Instrumented in `app/api/timing.py` (merged in PR #9, deployed 2026-12-21). Each accepted request's
`webhook accepted` log line carries `timings_ms`. Durations come from `perf_counter`; only
stage names and numbers are logged.

| Stage | What it covers |
|---|---|
| `auth_thread_wait`, `t1_thread_wait`, `sqs_thread_wait`, `t2_thread_wait` | waiting for a worker thread |
| `auth_pool_wait`, `t1_pool_wait`, `t2_pool_wait` | waiting for a pooled DB connection |
| `auth_exec` | API key lookup query |
| `read_body`, `parse_check_hash` | streaming the body; parsing, storability check and SHA-256 |
| `t1_exec`, `t2_exec` | insert or status update, including commit |
| `sqs_publish` | `send_message` call |
| `total` | handler entry to response |

Measured locally only (Docker on a 4-CPU Colima VM, local Postgres and ElasticMQ). Hosted
stage timings were not captured. Values are p50 / p95 in ms:

| Stage | 0.15 CPU, c=10 | 0.15 CPU, c=50 | 0.5 CPU, c=10 | 0.5 CPU, c=50 |
|---|---:|---:|---:|---:|
| auth thread wait | 3 / 200 | 197 / 904 | 1 / 5 | 9 / 81 |
| auth pool wait | 3 / 195 | 390 / 1,302 | 1 / 5 | 19 / 95 |
| auth query | 96 / 317 | 101 / 601 | 5 / 65 | 7 / 75 |
| read body | 1 / 196 | 96 / 815 | 1 / 3 | 1 / 63 |
| parse, check, hash | 0.2 / 8 | 0.2 / 2 | 0.1 / 0.2 | 0.1 / 0.2 |
| T1 pool wait | 3 / 194 | 479 / 1,599 | 1 / 7 | 90 / 185 |
| T1 insert and commit | 103 / 490 | 199 / 795 | 6 / 65 | 11 / 86 |
| SQS publish (ElasticMQ) | 93 / 387 | 100 / 590 | 4 / 60 | 5 / 64 |
| T2 update and commit | 95 / 307 | 96 / 405 | 5 / 65 | 7 / 69 |
| **total** | **804 / 2,103** | **4,609 / 6,391** | **88 / 179** | **388 / 611** |
| client-side throughput | 9.2 req/s | 9.6 req/s | 106 req/s | 104 req/s |

Executing versus waiting:
- **Real work is small.** Parse, check and hash take under 0.2 ms. At 0.5 CPU, each DB
  query or SQS call takes about 5 ms at p50.
- **At 0.15 CPU almost everything is waiting.** Stage times cluster at multiples of about
  100 ms, the CFS period, whatever the stage does. The container's `cpu.stat` showed
  3,740 throttled periods out of 4,152 (90%), and 687 s of throttled time.
- **Pool and thread waits are a consequence, not the cause.** They grow at concurrency 50
  because throttled requests hold connections longer. With the CPU raised to 0.5, pool
  wait shrinks to 19–90 ms at p50, and the pool (max 10) becomes the next visible queue
  at high concurrency.
- **Not all time falls inside a stage.** `total` exceeds the sum of the stages. The rest
  is time the async handler waits to be resumed on the event loop between stages, which
  is also CPU starvation at 0.15. It is not instrumented separately.

## 4. Hypotheses checked

| Hypothesis | Verdict | Evidence |
|---|---|---|
| API CPU (free plan) | **Confirmed bottleneck** | pinned at limit; 90% of periods throttled locally; 0.15 → 0.5 CPU raised local throughput about 11× |
| Database pool too small | Secondary | waits shrink when CPU rises; matters only at concurrency ≥ 50 on 0.5 CPU |
| Thread pool limit (40 tokens) | Not limiting | thread waits track CPU throttling; at most about 50 requests in flight |
| Postgres CPU or locks | Not the current limit (inferred); next candidate | hit 0.1 in bursts; local Postgres was uncapped and the API still plateaued at 0.15 CPU. Lock statistics not collected. |
| SQS latency or throttling | Not limiting (inferred) | no `enqueue failed` warnings. The `received` fallbacks at concurrency 100 were budget expiry under CPU starvation, not SQS errors. Hosted publish latency not measured. |
| Load generator | Not limiting | the same Mac drove the local API at more than 100 req/s; undici keeps connections alive |
| Status polling contention | Not in these runs | polling began after sends finished; a mixed send-and-poll run was not done |
| Worker | Separate ceiling for processing, not acceptance | about 15 events/s at ≤ 0.12 CPU: one thread, one message per receive, several network round trips per event |

## 5. Recommendations, ranked

| # | Change | Expected impact | Complexity | Needs approval |
|---|---|---|---|---|
| 1 | Run the API on Starter (0.5 CPU) | Large. Locally 9 → about 100 req/s. Hosted, expect at least 3× (≥ 50 req/s), to be confirmed by the comparison below. Should also remove the `received` fallbacks seen at concurrency 100. | None (plan switch, about $7/month, prorated) | Yes (infrastructure) |
| 2 | Raise worker throughput: a second worker instance (already validated as safe locally), or receive up to 10 messages per poll | Removes the about 15/s end-to-end ceiling that appears once #1 lands | Low (instance) / medium (code) | Yes |
| 3 | Use one pooled connection for auth plus T1 (two checkouts become one), keeping T1's commit before publishing | Small CPU and latency saving per request; no change to guarantees | Medium | Yes (code) |
| 4 | Upgrade Postgres if the worker is scaled | Avoids the next saturation point (0.1 CPU) | None (plan switch) | Yes |
| 5 | Revisit API pool size (10) after #1 | Helps only at concurrency ≥ 50 | Low | Yes (pool size) |

Not recommended: more uvicorn workers on a single fractional CPU (no extra CPU to use), and
anything that drops T2 or publishes before the T1 commit (would weaken the
recovery guarantees).

## 6. Proposed Starter comparison (not run)

Same workload and worker configuration, one variable changed:

1. The stage timings are now deployed, so the run also records hosted stage timings and
   real SQS publish latency.
2. Switch the API to Starter; leave the worker (Starter ×1) and Postgres (free) as they
   are.
3. Run `scripts/benchmark-sweep.sh` with the same levels
   (`1:120 5:500 10:1000 20:1000 50:1000 100:1000`), the same 45 s pause and SQS sampling.
4. Pull Render CPU, memory and connection metrics for the window, and summarise stage
   timings with `scripts/webhook_timings.py` from the API's logs.
5. Compare throughput, latency, end-to-end latency and queue depth with this baseline.
   If accepted throughput passes about 15/s, expect the queue to grow (the worker ceiling),
   which is the case for recommendation #2.

Cost: a few cents for the hour on Starter.

## Method and limitations

- Tools: sender `npm run workload` and `scripts/benchmark-sweep.sh` (mock sender repo); API instrumentation and `scripts/webhook_timings.py` (this repo); Render metrics; AWS CLI queue attributes.
- Raw results were kept locally and are not committed.
- One run per level; no repeats, so there are no confidence intervals. The earlier
  one-worker runs (16.9 and 18.1 req/s at concurrency 10) agree with this sweep to within
  about 10%.
- Hosted stage timings were not captured: the instrumentation was deployed after the sweep.
  Breakdowns come from a local reproduction whose CPU is not Render's, so the local
  0.15-CPU ceiling (9 req/s) is lower than the hosted one (16 req/s). The local container
  also ran a Docker health check inside the same CPU quota.
- Render metrics have 30 s resolution, so short bursts are averaged out.
- Not measured: Postgres lock waits and transaction latency on the server, hosted SQS call
  latency, and a run with sends and status polling interleaved.
- The uncapped local run topped out at about 100 req/s, the same as 0.5 CPU, so above
  0.5 CPU something else (likely Postgres, the pool or the event loop) sets the local
  limit. Not investigated.
