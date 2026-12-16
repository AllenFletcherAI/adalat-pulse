# THREAT MODEL & SECURITY POSTURE: ADALAT-PULSE
**Standard:** ASD-STE100 Simplified Technical English
**System:** Adalat-Pulse
**Matches code at:** branch `hardening/phase2-4`

This file states only what the code enforces. Each lock names the file that enforces it. Open gaps are listed in Section 4.

---

## 1. Attacker Profiles and Locks

| Attacker | Attempt | Damage | Lock in the code |
| :--- | :--- | :--- | :--- |
| **1. Anonymous caller** | POSTs a fake OPTIMAL report or triggers an Airtable bulk sync. | A bad courtroom is cleared. Records are overwritten. | Every write needs a personal operator token (`Authorization: Bearer`). Tokens are stored as SHA-256 hashes only. `src/auth.py`, `src/database.py` (`operators`). |
| **2. Operator outside their state** | Uses a valid token to write a report for another state. | Wrong state data. | Each token lists its states. A write for another state returns 403. Airtable bulk sync is admin-only. `require_state_access`, `require_admin` in `src/auth.py`. |
| **3. Rogue operator with false claims** | Sends NaN or Inf metrics, or answers "the fan is off" to clear a CRITICAL reading. | A session starts on audio the ASR cannot transcribe. | NaN and Inf are rejected (`allow_inf_nan=False`, `src/models.py`). A typed remediation answer can lift DEGRADED, but never clears CRITICAL (`src/evaluator.py`). The dashboard refuses to submit when a measurement is missing (`submitDiagnosticReport`, `src/static/app.js`). |
| **4. Injection attacker** | Puts markup, quotes or control characters in a courtroom ID, bench name or interview answer. | Stored XSS in the dashboard. Airtable formula injection. SQL injection. | IDs: NFKC, control characters removed, strict `XX-TIER-UNIT` pattern, prefix must equal the state (`src/models.py`). Text fields are cleaned and length-bounded. SQL uses `?` binding only. Airtable uses `performUpsert` with typed fields, so no formula is built from input (`src/airtable_sync.py`). The dashboard escapes server strings (`escapeHtml`, `src/static/app.js`); interview questions and answers are set with `textContent`. |
| **5. Hostile web page** | Calls the API or opens the WebSocket from another site in the operator's browser. | Cross-site writes or probe floods. | CORS allows the same origin only; extra origins need `ALLOWED_ORIGINS`. Credentials are never allowed. The WebSocket checks the `Origin` header. CSP, `X-Frame-Options: DENY`, `nosniff`, referrer and permissions policies on every response (`src/main.py`). |
| **6. Flooder** | Opens many probe sockets or sends huge frames. | CPU and memory exhaustion. | WebSocket caps: connections (`WS_MAX_CONNECTIONS`), frame size (close 1009), messages per second, pending pongs. The slot is reserved before `accept()`. Read endpoints bound `limit` to 1..200 (`src/main.py`). |
| **7. Secret leaker** | Commits API keys. | Slack, Linear and Airtable tokens become public. | `.env` and `*.db` are in `.gitignore`. `.env.example` holds placeholders only. Phase 1 found no secret in git history. |

---

## 2. Operating Rules

- **Tokens:** create, list and revoke with `python -m scripts.manage_operators`. The plain token is shown once. A revoked token returns 401.
- **API docs:** `/docs` and `/openapi.json` return 404 unless `API_DOCS_ENABLED=true`.
- **Demo data:** demo courtrooms and incidents are inserted only when `SEED_DEMO_DATA=true`. Do not set it in production.
- **Non-root container:** the Docker image runs as `adalat_ops` (UID 1001).
- **Microphone:** audio is analysed in the browser. No audio is recorded or uploaded. Only measurements (SNR, clarity, sample rate, device name) are sent.
- **Tests:** an autouse fixture sets every integration secret to `None`, so the test suite never calls Slack, Linear or Airtable.

---

## 3. Accepted Risks

| Risk | Why it is accepted | Upgrade trigger |
| :--- | :--- | :--- |
| CSP allows `'unsafe-inline'` scripts and styles. | The Tailwind Play CDN needs it. | Build Tailwind to a static CSS file, then remove `'unsafe-inline'`. |
| Operator token is kept in browser `localStorage`. | Chosen "paste once" flow. Escaping and CSP reduce XSS risk. | Move to an HttpOnly session cookie if XSS risk rises. |
| Anyone who can reach the server can read the fleet and incident feeds. | Read-only views are open by design. | Put the app behind Cloudflare Tunnel with Access (Phase 3, Step 12). |

---

## 4. Open Gaps (Phase 3)

| Gap | Current state | Planned fix |
| :--- | :--- | :--- |
| No audit log of who wrote what. | Reports are stored, but not linked to an operator. | Step 9: append-only `audit_logs` table. |
| Slack, Linear and Airtable calls run inline. | A slow integration slows the report response (httpx timeout 8 s). Failures are caught and stored as status text. | Step 10: background queue with retry, Airtable at 5 req/s or less. |
| No HTTP rate limit on report POSTs. | Only the token requirement limits writes. | Step 12: edge rate limiting through Cloudflare. |
| No TLS in the app itself. | Uvicorn serves plain HTTP. | Step 12: Cloudflare Tunnel terminates TLS; the app listens on 127.0.0.1. |
