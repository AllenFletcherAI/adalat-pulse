# Adalat-Pulse Stakeholder Demo Script

Length: about 5 minutes, in 6 segments. No segment runs over 76 seconds.
Structure follows the Peak-End Rule: the audience remembers the strongest moment and the last one.

- **Peak (Segment 4):** an operator's answer cannot clear a CRITICAL courtroom. The gate holds.
- **End (Segment 6):** one concrete rollout action, with an owner and a date.

Every number below comes from the code or the clip manifest. Do not change thresholds for the demo.

## Before the audience arrives (not on the clock)

1. Pick the target.
   - **Rehearsal:** use the sandbox server (`adalat-pulse-sandbox` in `.claude/launch.json`, port 8002). Its integrations are blank, so nothing reaches Slack, Linear or Airtable.
   - **Live demo:** use the real server. A CRITICAL report then queues a **real** Slack alert and a **real** P0 Linear issue. Warn the on-call channel first, or keep the CRITICAL beat on the sandbox.
2. Start the server on loopback: `.\.venv\Scripts\uvicorn.exe src.main:app --host 127.0.0.1 --port 8000`.
3. Open the dashboard. Paste your operator token once when asked; it stays in this browser.
4. Put the token in the terminal session for Segment 4. Never show it on screen:

   ```powershell
   $env:ADALAT_TOKEN = Read-Host -AsSecureString "Operator token" | ConvertFrom-SecureString -AsPlainText
   ```

   (Windows PowerShell 5.1 has no `-AsPlainText`. There, paste the token into `$env:ADALAT_TOKEN` with the screen share paused.)
5. Check the clip loads: bench `DL-HC-CRT04`, sample P1 (`/static/audio/sessions/dl_hc_crt04_p1.mp3`).
   It is a real public court session in English, measured SNR 28.8 dB and clarity 79.0%.
6. Check that bench `DL-HC-CRT04` was **not** left CRITICAL by a rehearsal on the target server.
   While a bench's latest stored verdict is CRITICAL, the WebSocket probe replays a router fault
   (3 to 12 percent dropped packets), so Segment 1 would show NO-GO. Rehearse on the sandbox, or
   end the rehearsal with a passing check of that bench.
7. Close every other tab. Turn off notifications.

## Segment 1 (0:00 to 0:30): the verdict first

**Screen:** the dashboard, already showing the fleet. Select bench `DL-HC-CRT04` and baseline "HC Leased Line (35ms)". Press **Verify Courtroom**.

**Say:**
> "Before a hearing starts, this is the only question that matters: can speech recognition run in this courtroom right now? The dashboard answers in one word. Delhi High Court Bench 04: all four gates cleared. The session can start."

**Point at:** "4/4 Gates Cleared, CLEARED", then the four network readouts. (Sandbox check: score 93.4 percent.)

## Segment 2 (0:30 to 1:40): real court audio

**Screen:** press **Play Court Audio** (P1). Let it play for about 15 seconds.

**Say:**
> "This is a real public court recording, not a test tone. The dashboard measures the actual signal in the browser: 28.8 dB signal-to-noise at a 48 kHz sample rate. Koyal needs at least 12 dB and 16 kHz, so this bench passes. The spectrum and the scope show what the microphone hears, and the transcript lines up word by word."

**Point at:** the spectrum, the SNR readout, the transcript alignment.

## Segment 3 (1:40 to 2:50): a degraded uplink

The dashboard's **Override** inputs only preview gate colours on screen. **Verify Courtroom** always
runs a fresh probe and submits what it measured, so typed numbers never reach the server (checked on
the sandbox: Override 1.2 then Verify submitted 0.0 and stayed CLEARED). The degraded report therefore
goes through the API, from a terminal shown next to the dashboard.

**Screen:** run:

```powershell
$report = @{ courtroom_id="DL-HC-CRT04"; state="DL"; bench_name="Delhi High Court Bench 04"
  network=@{ latency_ms=40; jitter_ms=5; packet_loss_pct=1.2; ws_rtt_ms=50 }
  hardware=@{ mic_sample_rate_hz=16000; snr_db=28.8 } }
$h = @{ Authorization = "Bearer $env:ADALAT_TOKEN" }
$r = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/telemetry/report -Headers $h -ContentType application/json -Body ($report | ConvertTo-Json -Depth 5)
$r.verdict; $r.evaluation.pending_questions[0].prompt
```

Expected: `DEGRADED`, then "Elevated packet loss detected (1.2%). Which network uplink is currently active on the courtroom terminal?"

**Say:**
> "Now the uplink gets worse: 1.2 percent packet loss. That is above the 0.5 percent comfort line but under the 2 percent hard limit. The verdict is DEGRADED. The hearing can still run, and the system asks the technician one question: which uplink is active? The answer it wants is a physical action, not an opinion. Note what the dashboard will not do: you cannot type a better number into it and submit. It only sends what it measures."

**Point at:** the DEGRADED verdict and the question text.

## Segment 4 (2:50 to 4:00): the peak, an answer that is not enough

The dashboard does not show interview questions yet (see "Known gaps"), so the answer also goes through the API.

**Screen:** send the technician's answer for the same report:

```powershell
$body = @{ courtroom_id="DL-HC-CRT04"; question_id="Q-NET-UPLINK"
  selected_option="Switched to Secondary 4G Backup Dongle"; remediation_applied=$true
  original_report=$report } | ConvertTo-Json -Depth 5
(Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/telemetry/interview -Headers $h -ContentType application/json -Body $body).verdict
```

Expected: `OPTIMAL`.

**Say:**
> "The technician plugs in the 4G backup dongle and says so. Because the measured loss was already under the hard limit, the system credits the fix: OPTIMAL."

**Screen:** set the loss to 2.5 percent and send the same answer:

```powershell
$report.network.packet_loss_pct = 2.5
$body = @{ courtroom_id="DL-HC-CRT04"; question_id="Q-NET-UPLINK"
  selected_option="Switched to Secondary 4G Backup Dongle"; remediation_applied=$true
  original_report=$report } | ConvertTo-Json -Depth 5
(Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/telemetry/interview -Headers $h -ContentType application/json -Body $body).verdict
```

Expected: `CRITICAL`. (On the live server this also queues a real Slack alert and Linear issue.)

**Say:**
> "Now the loss is 2.5 percent, past the hard limit. The technician gives the same answer. The verdict stays CRITICAL. A typed answer is not a measurement. Above the hard limit, only a new measurement can clear a courtroom. That rule is in the code and covered by tests, and nobody can talk their way past it."

Pause here. This is the moment to land.

## Segment 5 (4:00 to 4:50): what happens next, without anyone watching

**Screen:** the incident feed. The new CRITICAL incident shows Slack and Linear as "Pending", then "Delivered" after the next poll (live server only).

**Say:**
> "The alert does not depend on this request finishing. The report, the incident, the audit record and the delivery job are saved in one transaction. A background worker delivers to Slack and Linear and keeps retrying a CRITICAL alert until it lands. If one is stuck for five minutes, the dashboard says so in red. Every write is logged against the operator who made it."

**Point at:** the delivery status, then the alert-health line if it shows.

## Segment 6 (4:50 to 5:20): the end, one rollout action

**Say:**
> "Next step: pilot Adalat-Pulse in the 3 Delhi High Court benches for two weeks of pre-hearing checks. The field team runs one check before each hearing. We review every DEGRADED and CRITICAL verdict at the end of week one. I need one named court IT contact, and the Cloudflare hostname approved, by [date]."

Stop there. Do not add a summary slide after the ask.

## Known gaps (say them if asked; do not hide them)

- The dashboard does not yet show interview questions or send answers. The API does both (Segments 3 and 4).
- Override inputs are a visual preview only; Verify always submits the measured values.
- Delivery is at-least-once. A Linear retry checks for an existing issue first, but that check depends on Linear's search index (best-effort).
- The WebSocket probe replays a stored CRITICAL fault for a bench until a passing report replaces it. This is a simulation inside the measurement path; say so if asked how loss was measured.
- One server process only. Backups are local; copy `data/backups/` off the machine for disaster recovery.

## Rehearsal checklist

- [ ] Each segment timed under 76 s (read the lines aloud with a timer).
- [ ] Segments 3 and 4 run on the sandbox: `DEGRADED`, then `OPTIMAL`, then `CRITICAL`.
- [ ] The token never appears on screen or in the terminal history shown to the audience.
- [ ] Live run only: the on-call Slack channel was warned about the demo alert.
