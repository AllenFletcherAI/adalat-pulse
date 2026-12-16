# Council Transcript: Phase 3 Durable Delivery and Audit Log
**Date:** 2026-12-16
**Advisor mapping (anonymized letters used in peer review):** A = Executor, B = Contrarian, C = Outsider, D = First Principles Thinker, E = Expansionist

## Framed Question
Adalat-Pulse is a FastAPI app (Python 3.11, Pydantic v2, httpx) on SQLite in WAL mode, run as one uvicorn process on a Windows host, later behind Cloudflare Tunnel. Today POST /api/v1/telemetry/report runs inline and in sequence: evaluate, then on CRITICAL a Slack webhook (8 s timeout) and Linear issueCreate (8 s), save_incident with status strings, save snapshot, then Airtable find-by-formula plus create-or-update (10 s). Admin bulk sync does one find plus one write per courtroom, unpaced. Decide: (a) an append-only audit log of operator writes; (b) moving Slack, Linear and Airtable off the request path with retries, Airtable at 5 req/s or less, batched by 10. Constraints: CRITICAL alerts survive restart; no Redis or Celery; worker inert in tests; keep WAL; never loosen thresholds; JSON logs without secrets; Sentry optional with send_default_pii=False. Goal: smallest correct design.

## Advisor Responses (anonymized letters)
**Response A:**
Build one SQLite outbox table, one polling worker, one audit table. (a) audit_log(id, ts, operator_id, action, courtroom_id, state, detail_json) with BEFORE UPDATE / BEFORE DELETE triggers that RAISE(ABORT); write in SAME transaction as the operation; never tokens or payload bodies; log only writes (report, admin sync, operator create/revoke). (b) outbox(id, kind, dedupe_key UNIQUE, payload_json, status DEFAULT 'PENDING', attempts, next_attempt_at, last_error, created_at); kinds slack/linear/airtable; CRITICAL inserts slack+linear rows in same transaction as save_incident and snapshot; Linear dedupe_key incident_id:linear, store a client marker in the issue title and search before create on retry; Airtable dedupe_key courtroom_id with upsert so newer pending row replaces payload (coalesce). Worker: lifespan asyncio task, skipped if no secret set; every 1s pick PENDING due rows; slack/linear one at a time; airtable up to 10 rows, one batch PATCH performUpsert on courtroom key, sleep 0.25s; backoff min(2**attempts*5, 900)s + jitter; 4xx except 429 -> DEAD; CRITICAL rows never DEAD on 5xx/network; on startup reset SENDING -> PENDING. Response returns QUEUED. JSON formatter with field allowlist; sentry only with DSN, send_default_pii=False. Test: insert row, new app, worker sends once. Skipped: dead-letter UI, metrics, multi-process lock. Accepts duplicate Slack after crash.

**Response B:**
Four fatal flaws unless fixed. 1) Enqueue and incident must share one transaction or a crash between commits loses the alert. 2) At-least-once delivery creates duplicate Linear issues; put incident_id in issue title/description and search before create; Slack duplicates harmless; Airtable upsert keyed on courtroom_id. 3) A claim-less poller can double-send; need status, attempts, next_attempt_at and locked_until; reclaim expired locks. 4) Failures must be visible: after N retries mark DEAD and expose FAILED; do not let it stay QUEUED (shows Pending forever); drop slack_alert_sent boolean semantics and return outbox status. Also: Slack and Linear as independent rows so one hang does not block the other; Airtable coalesce per courtroom before batching, sleep >= 0.2s, honour 429 Retry-After; audit log same transaction, triggers block UPDATE/DELETE, log operator id not hash; tests: with no secrets mark rows SKIPPED immediately and do not start the task; single process only; Sentry before_send must scrub request bodies and Authorization headers.

**Response C:**
1) Restart survival is half the problem; claim/send then crash before marking done resends -> duplicate Linear issue; explicit states PENDING, IN_FLIGHT, DONE, FAILED; on startup treat IN_FLIGHT as unknown and look up Linear by a dedupe token in the title before resending. 2) 'Pending' on a CRITICAL alert cannot distinguish queued-2s from dead-1h; rename booleans to alert_status, show FAILED/overdue, add a stale-pending age threshold on the dashboard. 3) Audit log needs triggers, written in same transaction, operator id not token. 4) 'Batched by 10' conflicts with find-then-write; batching only works with upsert on a key field; send only latest snapshot per courtroom. 5) One worker owner: state single-process-only, enforce with an atomic UPDATE claim. 6) Inert worker: gate on no-secrets AND a lifespan flag so tests do not hide a never-started worker.

**Response D:**
The real problem: a CRITICAL event must be durably recorded in the same transaction as the evaluation; the rest is delivery. One outbox table (id, kind, dedupe_key, payload_json, status, attempts, next_at, last_error, created_at) inserted in same transaction as incident and snapshot; delete inline calls; no in-memory queue. Response semantics: QUEUED, UI already shows Pending. Worker: one lifespan task, every 1s claim due rows, backoff 2^attempts capped 5 min; CRITICAL retries forever with loud log after N attempts; others give up after ~8; on startup reset SENDING -> PENDING. Tests: worker not started when all secrets None. Duplicates: at-least-once, Linear stores issue id and checks existing by dedupe_key; Slack duplicates acceptable. Airtable: coalesce per courtroom, 10 per tick, performUpsert on merge field, sleep 0.2s; bulk sync just enqueues. Audit: separate append-only table, same transaction, triggers RAISE on UPDATE/DELETE, never tokens. Skip priorities, dead-letter UI, generic job framework.

**Response E:**
The outbox is the product. Generic durable job table outbox(id, kind, dedupe_key UNIQUE, payload_json, status, attempts, next_attempt_at, last_error, created_at); one lifespan task inert with no secrets; insert in same transaction as incident and snapshot. dedupe_key linear:{courtroom}:{incident_id}; store Linear issue id; on retry look up by key first. Audit log with triggers, same transaction, request_id; later a hash chain for tamper evidence courts would value. Airtable: coalesce latest per courtroom, batches of 10 via performUpsert on courtroom key (removes find-by-formula), sleep 0.2s; bulk sync becomes enqueue N. Outbox status feeds the response and a 'delivery health' tile; /admin/outbox dead-letter view with replay; future channels (WhatsApp, SMS) are new kinds. Not checked: whether Airtable base has a unique courtroom field for upsert. Risk: single worker stuck on an HTTP call delays the queue; keep per-call timeouts.

## Peer Reviews
All five reviewers named **A (Executor)** strongest and **E (Expansionist)** the biggest blind spot (scope creep: hash chain, replay UI, new channels; no retry policy, no crash recovery, no CRITICAL-never-dies rule).

Gaps that all five advisors missed, as raised by the reviewers:
1. **A stuck CRITICAL alert is invisible.** Retrying forever on a dead webhook is still a silent miss. Needed: an age alarm (dashboard banner, log line, Sentry) for undelivered CRITICAL rows. (All 5 reviewers.)
2. **A's "4xx goes to DEAD" rule can silently drop a CRITICAL alert**, for example a revoked webhook giving 404. A CRITICAL failure must stay loud. (Reviewer 4.)
3. **Alerting disabled in production is not reported.** With no Slack secret, CRITICAL rows stay SKIPPED and nobody is warned. (Reviewer 1.)
4. **SQLite write contention on Windows:** BEGIN IMMEDIATE for the claim, busy_timeout, short worker transactions. (Reviewers 2, 3, 4.)
5. **The worker task can die silently** on an unhandled exception; it needs a supervisor loop. Graceful cancel on shutdown. (Reviewers 1, 2, 4.)
6. **Linear search-before-create is racy** (search index lag). The client marker plus an untested lookup path is weak; prove it with a test. (Reviewers 1, 5.)
7. **Airtable 429 Retry-After and partial-batch failure:** one bad record fails the batch of 10. (Reviewer 2.)
8. **Growth and retention** of the outbox and audit tables. The backups cover the new tables because the backup copies the whole file. (Reviewers 1, 2, 3, 5.)
9. **Audit triggers do not stop DROP TABLE or file edits.** State the real guarantee. (Reviewers 1, 5.)
10. **Sentry needs before_send scrubbing** of the Authorization header and body; send_default_pii=False alone is not enough. Add redaction tests for logs. (Reviewers 2, 3, 5.)
11. **The worker needs a test with a fake transport**, not only an inert-in-tests check. (Reviewer 4.)

## Chairman Verdict

### Where the Council Agrees
- A SQLite outbox and an append-only audit table, written in the same transaction as the operation. No in-memory queue.
- One lifespan worker task. No Redis or Celery.
- At-least-once delivery, so every row has a dedupe key.
- Airtable uses performUpsert on the courtroom key, not find-by-formula, and coalesces pending writes per courtroom.
- Audit triggers block UPDATE and DELETE. Log the operator id, never tokens or bodies.
- The worker is inert in tests, but tests still exercise it through a fake transport.

### Where the Council Clashes (and resolution)
- **4xx handling:** CRITICAL rows never go DEAD. They stay PENDING, back off, and raise an alarm.
- **Retry bounds:** CRITICAL retries without a cap, with a capped backoff. Non-CRITICAL rows go to FAILED after 8 attempts.
- **Linear dedupe:** store the external id on success, and search by a marker before a retry. This is best-effort, and it is tested.
- **Scope:** skip the hash chain, replay UI and new channels.
- **Response wording:** return QUEUED. The dashboard shows FAILED and overdue states.

### Blind Spots the Council Caught
- A stuck CRITICAL alert is a silent miss.
- Alerting disabled in production goes unreported.
- The worker can die on an unhandled exception.
- SQLite write contention on Windows.
- Airtable 429 and partial-batch failure.
- Outbox and audit growth.
- Triggers do not stop DROP TABLE or file edits.
- Sentry needs before_send scrubbing.

### The Recommendation
- **Tables:** `audit_log` (with triggers) and `outbox(kind, dedupe_key UNIQUE, critical, payload_json, status, attempts, next_attempt_at, locked_until, external_id, last_error)`.
- **States:** PENDING, IN_FLIGHT, DONE, FAILED, SKIPPED.
- **Claim:** `BEGIN IMMEDIATE` with a lease, committed before the HTTP call.
- **Backoff:** `min(5 * 2^attempts, 900)` s plus jitter. A 429 honours Retry-After.
- **Airtable:** batches of 10 through upsert, 0.25 s between batches.
- **Worker:** a supervisor loop, cancelled on shutdown, started only when a secret is set.
- **Alarm:** CRITICAL rows not DONE after 5 minutes are logged at ERROR and shown in a dashboard banner. A startup warning fires when CRITICAL alerting is disabled.
- **Logs and Sentry:** JSON logs with a field allowlist. Sentry `before_send` scrubbing.
- **Tests:** crash-recovery, fake-transport and redaction tests.

### The One Thing to Do First
Add the `audit_log` table with triggers. Write it in the same transaction as the next operator write.
