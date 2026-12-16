# Adalat-Pulse — Dual-Agent Workspace Guide

> **Single source of truth for Antigravity (primary) and Claude Code (secondary) while finishing Adalat-Pulse.**

- **Repository:** https://github.com/AllenFletcherAI/adalat-pulse
- **Environment:** `.\.venv\Scripts\python.exe` (rebuilt via `uv venv .venv && uv pip install -r requirements.txt`)
- **Run Tests:** `.\.venv\Scripts\pytest.exe -v tests/`
- **Run Server:** `.\.venv\Scripts\uvicorn.exe src.main:app --host 127.0.0.1 --port 8000` (public access only via Cloudflare Tunnel, `docs/DEPLOY.md`)
- **JS Syntax Check:** `node -c src/static/app.js`
- **Key Docs (Read First):**
  - `docs/HANDOVER.md` — Current state (ADR-040), open risks, and next steps
  - `docs/CONSTRAINTS.md` — Non-negotiable Koyal ASR thresholds and WAL invariants
  - `docs/DECISIONS.md` — Architecture Decision Records
  - `docs/TESTING.md` — Verification harness and CDP checks
