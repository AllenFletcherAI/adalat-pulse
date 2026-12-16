# Adalat-Pulse -- Phase 1 Audit Report

- **Date:** 2026-12-16
- **Base commit:** `ffc1070`
- **Scope:** Handoff.md Section 7B, Phase 1. This is a read-only audit. It changes no source files.
- **Status:** Waiting for owner approval. No Phase 2 or Phase 3 fix is applied.

This report is a careful first pass by a tool. It is not legal advice and not a penetration test. Items marked "owner" or "lawyer" need a human decision.

---

## 0. Plan, Assumptions, and How the Audit Ran

**Assumptions (stated in chat before any file was written):**
1. Phase 1 writes only new artifacts: `graphify-out/` and this report. Both are untracked.
2. The user's seed prompt overrides Section 7B where they differ. So `stack-diagram` moves to Phase 4.
3. "Verified" means observed in a tool run or a source line. All other items have a status label.

**Audit legal profile (from code, plus cautious defaults for the open questions in Section 9):**
- Users are Indian court staff (11 partner states).
- The data includes courtroom identifiers, bench names, mic device labels, and network metrics.
- Microphone audio is analysed in the browser only (`app.js:1431`). No `MediaRecorder`, `Blob`, `FormData`, or `sendBeacon` exists in `app.js`. So no raw audio leaves the browser.
- Live integrations are configured. `GET /api/v1/health` returns `slack_configured`, `linear_configured`, and `airtable_configured` as `true`.

**How the audit ran:**

| Step | Tool | Result |
|---|---|---|
| Graph index | `graphify` on `src/` | Built 328 nodes, 569 edges, and 21 communities. Wrote `graphify-out/graph.json`, `GRAPH_REPORT.md`, and `graph.html`. Used about 135k tokens. Skipped the 103 `.mp3` files (audio fixtures, not code). **Health warning:** 56 dangling-endpoint edges. These are AST call edges to unresolved names, and the graph is still usable. |
| Static UI detector | `impeccable detect src/static/index.html` (global CLI v4.13.2) | Found 47 raw findings. The skill's bundled launcher is missing, so the audit used the global CLI. The URL scan (`impeccable detect --viewport 1872x890 http://localhost:8001/`) failed with "Failed to launch the browser process". |
| Live inspection | chrome-devtools MCP + Lighthouse (desktop) + performance trace | Accessibility 85, Best Practices 96. LCP 452 ms, CLS 0.00. |
| Design laws | `charles-design-laws`, `ui-craft` | Section 3 |
| Security and privacy | `launch-check` -> `condom` (security + legal) | Sections 1 and 2 |

**Environment notes:**
- PID 18936 holds port 8000. This audit did not start that process and did not stop it. The preview server ran on **port 8001**.
- `graphify-out/` is **not** in `.gitignore`, so it shows in `git status`. `.gitignore` is unchanged.
- Proof safety: the 8001 server has live Slack, Linear, and Airtable credentials. **This audit sent no POST to it.** All write-path proofs ran in-process. They used Pydantic models, `evaluate_telemetry()`, or a `TestClient` with stubs for Slack, Linear, Airtable, and the DB.

---

## 1. Prioritized Findings -- Security and Safety Rules

Status key: **CONFIRMED** = proved with evidence. **LIKELY** = the code shows it, but no live proof was run. **CLEAR** = checked and fine.

### P0 -- Breaks a Non-Negotiable Constraint

| # | Finding | Status | Evidence | What could happen | Proposed fix (Phase 2) |
|---|---|---|---|---|---|
| S1 | **`snr_db = NaN` clears a session (Hard Rule #1).** | CONFIRMED | `src/models.py:67` puts no bounds on `snr_db`, and Pydantic accepts `NaN`. FastAPI parses the JSON literal `NaN`. `src/evaluator.py:280` and `:285` (`effective_snr < ...`) are both False for NaN. Proof: `TestClient` POST of `{"snr_db": NaN}` -> `200 {"verdict":"OPTIMAL","can_start_session":true}`. | A buggy client or a hostile caller clears a courtroom for ASR with no valid acoustic reading. | `snr_db: float = Field(..., allow_inf_nan=False, ge=-60, le=120)`. Also add `allow_inf_nan=False` to every float in `NetworkMetrics` and `HardwareMetrics`. `jitter_ms=inf` is accepted now. It gives CRITICAL, so it is safe today, but it is still accepted. Add a regression test. |
| S2 | **A client-claimed remediation clears a measured CRITICAL breach.** | CONFIRMED (needs your decision) | `src/evaluator.py:206-214` adds +6.0 dB SNR or -0.8% loss from an `interview_responses` string, with no re-measurement. Proof: SNR 8 dB -> `CRITICAL/False`. The same SNR plus `{"Q-AUDIO-FAN":"Fan Turned Off"}` -> `DEGRADED/True`. Loss 2.7% plus the 4G claim -> `DEGRADED/True`. | One typed answer clears a session that the measured numbers fail. This conflicts with CONSTRAINTS.md Hard Rule #1. ADR Level 3 (`docs/DECISIONS.md:47-50`) designed this credit. | **Owner decision.** Option A: the remediation credit may lift DEGRADED to OPTIMAL but never CRITICAL to anything. Option B: remediation forces a fresh probe and mic re-measurement before re-evaluation. |

### Critical -- Anyone Who Can Reach the Port

| # | Finding | Status | Evidence | What could happen | Proposed fix |
|---|---|---|---|---|---|
| S3 | **No authentication on any endpoint. Unauthenticated calls write to Slack, Linear, and Airtable.** | CONFIRMED (code + config; no live write sent) | `src/main.py:193`, `:348`, and `:411` have no auth dependency. The app binds `0.0.0.0` (`config.py:19`). `/api/v1/health` shows that all three integrations are configured. A CRITICAL report runs `dispatch_critical_incident` (`main.py:208`), and every report runs `sync_courtroom_to_airtable` (`main.py:214`). | Anyone on the network can post Slack alerts, open P0 Linear issues, and overwrite Airtable rows. They can also overwrite any courtroom's verdict in SQLite. | Phase 2: a shared operator token (`X-Adalat-Token` from `.env`) on every POST and on `/sync/airtable`. Phase 3: state-scoped RBAC. |
| S4 | **CORS reflects any origin, with credentials.** | CONFIRMED | `src/main.py:78-84`. Preflight from `Origin: https://evil.example` -> `access-control-allow-origin: https://evil.example` and `access-control-allow-credentials: true`. | With S3, any web page that an operator opens on the court LAN can drive the API from their browser. The app uses no cookies, so S3 is the main impact. | Set an explicit origin list from settings, and `allow_credentials=False`. |
| S5 | **Stored XSS through the incident feed.** | CONFIRMED client-side; LIKELY end-to-end | `src/models.py:141-144` only strips and uppercases `courtroom_id` (any characters, up to 64). `src/static/app.js:4270` puts `${inc.courtroom_id}` and `${inc.linear_issue_id}` into `innerHTML`. Proof in the live page: `renderIncidentsTable([{courtroom_id:'<IMG SRC=X ONERROR=&#95;&#95;XSS=1>'}])` ran the handler (`window.__XSS === 1`). HTML entities get past the uppercase step. Also `app.js:4031` (`benchName` into `innerHTML`, reached from an incident click at `app.js:4282`). | A crafted CRITICAL report runs script in every operator's dashboard. The end-to-end write was not sent, because it would fire real Slack and Linear alerts. | Server: `courtroom_id` pattern `^[A-Z]{2}-[A-Z]{2,4}-[A-Z0-9]{2,12}$` after NFKC. Client: `textContent` or an `escapeHtml()` at `app.js:4270` and `:4031`. |
| S6 | **Airtable formula injection.** | CONFIRMED (offline string build) | `src/airtable_sync.py:52` and `:106` build `{Courtroom ID} = '<id>'` from `courtroom_id`. The ID `X' OR TRUE() OR '` gives `{Courtroom ID} = 'X' OR TRUE() OR ''`, which matches any record. Then `PATCH` overwrites it (`:113`). | A crafted ID overwrites another courtroom's Airtable row. | Fixed by the S5 `courtroom_id` pattern. Also escape `'` and `\` in the formula. |

### High

| # | Finding | Status | Evidence | Proposed fix |
|---|---|---|---|---|
| S7 | No Unicode normalization or control-character stripping on IDs. | CONFIRMED | `'dl-hc-İ​<b>x</b>\x07'` validates as `'DL-HC-İ​<B>X</B>\x07'` (`models.py:141-144`). `docs/THREAT.md` says IDs are "stripped of control characters". | NFKC, then the S5 pattern. |
| S8 | Unbounded `limit` on read endpoints. | CONFIRMED | `main.py:396` and `:405`. `?limit=1` gives 1 row. `?limit=-1` gives all 28 rows (SQLite `LIMIT -1` means no limit). | `limit: int = Query(50, ge=1, le=200)`. |
| S9 | `/ws/probe` has no flood or size limits. | LIKELY (no load test, by design) | `main.py:109` accepts any client. There is no frame-size cap, no message-rate cap, and no connection cap. `pending_tasks` (`:132`) grows without bound while a fault profile is active. A non-integer `seq` raises and closes the socket (`:166`). | Cap the frame size and the message rate per connection, limit concurrent sockets, and drop frames when `len(pending_tasks)` exceeds N. |
| S10 | The report POST waits on third-party calls before it responds. | CONFIRMED (code) | `main.py:208` and `:214` call Slack and Linear (8 s timeout each, `alerts.py:92` and `:132`) and Airtable (10 s, `airtable_sync.py:50`) in sequence. The worst case is about 26 s per verdict. | Persist the result and respond, then run the integrations as background tasks. This becomes the Phase 3 queue. |
| S11 | Unbounded interview strings and mismatched IDs. | CONFIRMED (code) | `models.py:119-125`: `courtroom_id`, `question_id`, and `selected_option` have no length limits. `main.py:361` stores `feedback.courtroom_id`, but `:375` stores `report.courtroom_id`, and the two can differ. | Add `max_length`, and reject a request when the two IDs differ. |

### Medium / Low

| # | Finding | Status | Evidence |
|---|---|---|---|
| S12 | No security headers (CSP, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`). | CONFIRMED | `curl -I /` returns only `server: uvicorn`. |
| S13 | `/docs` and `/openapi.json` are public. | CONFIRMED | Both return 200. This is fine internally. Disable them, or put them behind auth, when the app faces the internet. |
| S14 | `/api/v1/health` shows the integration flags and `environment`. | CONFIRMED | `main.py:430-440`. Low. |
| S15 | `allow_methods=["*"]` exposes `PUT`, `DELETE`, and `PATCH` in preflight, but no route uses them. | CONFIRMED | Preflight response. Low. |
| S16 | Mic device labels go to Slack, Linear, and Airtable. | CONFIRMED (code) | `app.js:3240`. A small identifier leak. Low. |

### Passed Checks (CLEAR)

- **Secrets:** `.env` is not tracked (`git ls-files`). There is no `.env` in history. A `git log -p --all` grep for Slack webhook, Linear, and Airtable token patterns found 0 hits. `.claude/` holds only `launch.json`. `/static` serves only `app.js`, `index.html`, and `audio/`.
- **SQL:** every query uses `?` parameters (`database.py:326` and `:438`, among others).
- **WAL:** `PRAGMA journal_mode=WAL;` is set at `database.py:42`.
- **Sample rate:** a rate below 16000 Hz gives CRITICAL in `evaluator.py:269-272` (the model accepts it, and the gate rejects it).
- **State codes:** the `StateCode` enum enforces the 11 codes.
- **Outbound timeouts:** every `httpx` client has a timeout set.
- **No emojis** in `index.html` or `app.js` (Unicode range scan).

### `docs/THREAT.md` Claims vs Code

| THREAT.md claim | Code reality |
|---|---|
| "Courtroom IDs are strictly normalized and stripped of control characters" | False. Only `.strip().upper()` (S7). |
| "audit logs stored immutably in SQLite WAL" | No `audit_logs` table exists. Snapshots are ordinary rows (Phase 3a). |
| "Pre-flight probe requires live WebSocket round-trip verification" | The server trusts the metrics that the client sends to `/telemetry/report`. The WS probe and the report are not linked. |
| "strict CORS policies" | False. Any origin with credentials (S4). |
| "rate-limiting via reverse proxy" | No proxy exists. The app binds `0.0.0.0:8000` (Phase 3d). |

---

## 2. Privacy and Legal (Applies / Not Yet / Can't Tell)

| Item | Verdict | Notes |
|---|---|---|
| Live mic capture notice | **Applies -- gap (friction)** | `getUserMedia` runs only on a user action (`startMicrophoneTest`, `app.js:1412`), so the browser asks for permission. But the screen never says that audio is analysed locally and is never recorded or sent. In a courtroom, that sentence matters. Fix: one line under Calibrate. |
| India DPDP Act 2023 | **Can't tell** | Bench names and device labels are low-risk personal data. If voice or transcript data is ever stored, consult a lawyer before rollout. |
| Cookie or tracking consent | **Doesn't apply** | The app has no analytics or pixels. It does load third-party fonts (Fontshare, Google Fonts), and Google Fonts receives operator IPs. Self-host the fonts if that matters. |
| Terms, billing, children | **Doesn't apply** | Internal operations tool. No payments. |

---

## 3. UI / UX Findings (charles-design-laws + ui-craft + impeccable + Lighthouse)

**Job:** let a field technician decide, before a hearing, whether a courtroom can run Koyal ASR, and let ops watch fleet health and incidents.

**Tasks (ranked from the core task, assumed, because there is no usage data):**
1. Select a bench, run Verify, and read the go/no-go verdict.
2. Calibrate the mic or play court audio, then inspect acoustic quality.
3. Answer remediation questions on a degraded result.
4. Scan fleet health by state.
5. Triage incidents.
6. Sync Airtable (business goal).

**Missing pieces (broken):**
- No empty state for the incident feed. `renderIncidentsTable([])` leaves the table blank (live test, `app.js:4163`).
- No error state when the API fails. `pollIncidents` returns silently on `!res.ok`. The 6 hardcoded seed incidents at `app.js:1047-1132` then stay on screen as if they were real.

**Worst moment:** the backend is down. The dashboard keeps showing seed incidents and the last fleet numbers with no stale-data warning, so an operator trusts dead data.

| Severity | Law / rule | Where | Before | After |
|---|---|---|---|---|
| broken | Paradox of the active user / empty state | `app.js:4163` | The incident feed renders blank when there are 0 rows or a filter matches nothing. | One row: "No incidents match this filter" plus a "Clear filters" button. |
| broken | Honest data (ui-craft anti-slop) | `app.js:1047-1132`, `app.js` `pollIncidents` | Seed incidents show if the API fails. There is no stale or error indicator. | Start empty. On fetch failure, show "Feed offline -- last update HH:MM" and keep the last real data. |
| friction | Von Restorff / Cognitive load | `index.html:571` `#btn-run-diagnostic` | The primary action (Verify Courtroom) is a 28x28 icon-only shield. The label appears only on hover. It has a `title` but no `aria-label`. | Show the label "Verify" at rest, and add `aria-label`. It stays the single accent element. |
| friction | Accessibility (Lighthouse, 13 nodes) | `--text-muted` `#64748b` on `#0a0d14` to `#161d2e` | Contrast 3.53 to 4.08 against the 4.5 target (e.g. `#idle-posture-desc`, `-60s/-30s/Live`, `#donut-hover-hint`, `#spectral-mode-badge`). | Raise the dark-mode `--text-muted` to about `#8391a7` (a token change). |
| friction | Accessibility (Lighthouse `select-name`) | `index.html:627`, `:639`, `:655` | The `<label>` elements have no `for`, so 3 selects and the bench combobox are unnamed. Chrome reports 11 unlabeled fields, including the filter modals. | Add `for="input-courtroom-id"` and the other IDs, or `aria-label`. |
| friction | Accessibility (target size) | `#btn-combo-toggle` | 20x20 px. | 24x24 minimum. |
| friction | ui-craft motion / reduced motion | `index.html`, `app.js` (0 matches for `prefers-reduced-motion`) | `animate-ping` and `animate-pulse` dots (`app.js:262-263`, `:1448`, `:1826`, `:5096`) and canvas animations ignore reduced-motion settings. | Add one `@media (prefers-reduced-motion: reduce)` block that stops the decorative pulses. |
| polish | ui-craft GPU-only motion | `index.html:571`, `:576`, `:590`, `:599` | Pill expand uses `transition-all` on `max-width`, which is a layout property. | `transition: opacity, transform` with a clipped width, or accept it (small elements, under 200 ms). |
| polish | Law of common region (nested cards) | Spectral Equalizer and Packet Stream tiles (`index.html:1002`, `:1018`), Acoustic Scope (`:862-922`) | A bordered canvas box sits inside a bordered tile, giving 3 levels of boundary. | Drop the inner border and keep the canvas on the tile background. |
| polish | Type scale (impeccable `flat-type-hierarchy`) | `index.html:1047` and `:1090` `h3` use `text-xs` | Panel titles, body text, and labels are all 12 to 14 px. No `h1` or `h2` exists. | One step up for panel titles (`text-sm`), and a visually hidden `h1`. |
| polish | Launch polish | `GET /favicon.ico` returns 404 | Console error on every load. | Add a favicon `<link>` or a route. |

**impeccable raw-output triage (47 findings):**
- **cramped-padding (36): mostly false positives.** The static scan cannot resolve Tailwind CDN classes. Live computed padding is `8px` for `#tile-compliance-donut` (line 946) and `6px 12px` for `#status-idle-posture` (line 674). Only the 4 metric cards at `index.html:862`, `:882`, `:902`, `:922` (`p-1.5` = 6 px) are below 8 px. **Verified as polish.**
- **nested-cards (8):** these overlap the common-region row above.
- **flat-type-hierarchy (1):** in the table above.
- **pulsing-dot (1):** `index.html:690` sits in the active "Probing" state, so it is tied to live work. **False positive.** The `animate-ping` dots at `app.js:262` are a judgment call. They are covered by the reduced-motion row.

### UI Passed Checks
- Interaction latency (live, click to next frame): fleet sort 19 ms, incident sort 15 ms, command menu 40 ms, theme toggle 13 ms. All are under the 400 ms Doherty threshold.
- LCP 452 ms (local), CLS 0.00. 2,035 DOM nodes.
- A `Ctrl+K` command palette exists (`app.js:4941`).
- `.theme-switching` stops transitions during a theme swap (`index.html:201`, `app.js:1275`).
- Button press scale exists (`index.html:253`).
- No `scale(0)` entrances.
- A skeleton loader exists for the verdict (`index.html:699`).
- No purple or blue hero glow.

### Performance Notes (Low)
- No gzip: `index.html` is 139,759 B and `app.js` is 250,311 B uncompressed. Fix: `GZipMiddleware`.
- No `Cache-Control` on `/static` (ETag only).
- Polling runs every 5 s even in hidden tabs (`app.js:5294-5295`; 0 matches for `visibilityState`).
- The Tailwind Play CDN prints a "should not be used in production" warning. This is an accepted project constraint, so no action.
- An `AbortError: Transition was skipped` appeared once, caused by the audit's own double theme toggle. Low: the `startViewTransition` promise is not caught.

---

## 4. Proposed Phase 2 Order (for approval)

1. **S1** NaN/Inf guard, plus a regression test.
2. **S5 + S6 + S7** `courtroom_id` NFKC and pattern, plus escaping at `app.js:4270` and `:4031`, plus Airtable formula escaping.
3. **S3 + S4** operator token on writes, and an explicit CORS origin list.
4. **S8 + S9 + S11** input bounds and WS caps.
5. **S12** security headers and gzip middleware.
6. UI: incident empty and error states, seed-data removal, the Verify label, contrast token, label `for` attributes, reduced-motion block, and favicon.
7. Rewrite `docs/THREAT.md` so it matches the code.

**S2 needs your decision before it is coded.** **S10** moves to Phase 3 (the async queue).

## 5. Questions for the Owner (default assumption in brackets)

1. **S2 remediation credit:** may a typed operator answer ever clear a measured CRITICAL? [Assume no: Option A.]
2. **Users:** India only, internal court staff? [Assume yes. DPDP "can't tell" until the data scope is confirmed.]
3. **Courtroom audio:** will voice or transcripts ever be stored or sent off-device? [Assume no, as the code is today.]
4. **Deployment:** is any instance reachable beyond a trusted LAN today? [Assume yes for severity ranking.]
5. **Port 8000 (PID 18936):** is that your own server? [It was left running.]
6. **`graphify-out/`:** add it to `.gitignore`, or commit it? [Left untracked.]
