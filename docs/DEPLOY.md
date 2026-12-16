# Deploy: Cloudflare Tunnel, Backups, Restarts

This guide puts the gateway on a public HTTPS hostname without opening a port.
You run the sign-in and setup steps. Nothing here is automated against your account.

## 1. How it fits together

```
Browser --HTTPS--> Cloudflare edge --tunnel--> cloudflared (Windows service) --> 127.0.0.1:8000 uvicorn
```

- The app listens on `127.0.0.1` only. The tunnel is the only way in from outside.
- Cloudflare terminates TLS. No inbound firewall rule is needed.
- cloudflared keeps the public `Host` header, so the WebSocket Origin check passes with no change.
  Set `ALLOWED_ORIGINS` only if the dashboard is served from a different hostname than the API.

## 2. Prerequisites

- A domain on your Cloudflare account (the "zone").
- `cf` CLI (installed: `cf --version`) and `cloudflared` (installed: `cloudflared --version`).
- Your account ID: Cloudflare dashboard, any zone, right sidebar, "Account ID".

## 3. One-time setup

1. Sign in (opens a browser):

   ```powershell
   cf auth login
   ```

2. Preview what the script will send. This changes nothing:

   ```powershell
   .\scripts\setup_tunnel.ps1 -Hostname pulse.example.org -Zone example.org -AccountId <account-id> -DryRun
   ```

3. Run it for real from an **Administrator** PowerShell. It creates the tunnel `adalat-pulse`,
   routes the hostname to `http://127.0.0.1:8000`, adds a proxied CNAME, and installs
   cloudflared as a Windows service. The tunnel token is never printed.

   ```powershell
   .\scripts\setup_tunnel.ps1 -Hostname pulse.example.org -Zone example.org -AccountId <account-id>
   ```

4. Start the server on loopback:

   ```powershell
   .\.venv\Scripts\uvicorn.exe src.main:app --host 127.0.0.1 --port 8000
   ```

5. Open `https://pulse.example.org`. Writes still need an operator token
   (`python -m scripts.manage_operators create ...`).

Recommended extra: put a Cloudflare Access policy (email one-time PIN) in front of the hostname,
so only your staff can load the dashboard at all.

## 4. Run rules

- Run **one** uvicorn process (no `--workers`). The delivery outbox assumes a single worker.
- After any code change, restart uvicorn. The outbox resumes queued deliveries on start.
- The outbox worker starts only when Slack, Linear or Airtable is configured. With real
  credentials in `.env`, a restart begins delivering queued rows straight away.
- Logs print one JSON object per line. Set `SENTRY_DSN` in `.env` to turn on error reporting.
- Docker: the container must still bind `0.0.0.0` inside the container. Publish it on the host as
  `127.0.0.1:8000:8000` so only the tunnel reaches it.

## 5. Backups

Backups are local, checked with `integrity_check`, and the newest 14 are kept in `data/backups/`.

```powershell
.\.venv\Scripts\python.exe -m scripts.backup_db backup
.\.venv\Scripts\python.exe -m scripts.backup_db list
```

Daily at 02:00 with Windows Task Scheduler (run once; change the path if the project moves):

```powershell
schtasks /Create /SC DAILY /ST 02:00 /TN "AdalatPulseBackup" /TR "cmd /c cd /d C:\Users\admin\Projects\adalat-pulse && .venv\Scripts\python.exe -m scripts.backup_db backup"
```

Restore: stop the server first. The script checks the backup and saves the current database before replacing it.

```powershell
.\.venv\Scripts\python.exe -m scripts.backup_db restore --file data\backups\<file>.db --yes
```

Backups sit on the same disk as the database. Copy `data/backups/` off the machine for real disaster recovery.

## 6. Undo

```powershell
cloudflared service uninstall
cf tunnels list --name adalat-pulse
cf tunnels delete <tunnel-id>
```

Then delete the CNAME for the hostname in the Cloudflare dashboard (DNS, Records).
