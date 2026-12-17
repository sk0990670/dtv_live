# Automated Dynamic IPTV Playlist & EPG Generator

An automated Python + GitHub Actions + GitHub Pages pipeline that validates authorized, unencrypted IPTV streams and EPG schedules daily at **04:00 AM IST (`Asia/Kolkata`)** and publishes permanent, TiviMate-compatible URLs.

## Permanent URLs (After Deploying to GitHub Pages)

- **M3U Playlist:** `https://sk0990670.github.io/dtv_live/playlist.m3u`
- **XMLTV EPG:** `https://sk0990670.github.io/dtv_live/epg.xml`
- **Status Dashboard:** `https://sk0990670.github.io/dtv_live/`

> **Note on Private Repositories & GitHub Pages:** On **GitHub Free**, GitHub Pages is only available for **public** repositories. Publishing GitHub Pages from a **private** repository (`dtv_live`) requires **GitHub Pro**, **GitHub Team**, or **GitHub Enterprise** (or deploying the `public/` folder via Cloudflare Pages / Vercel / Netlify).

---

## Project Architecture

- `scripts/channel_fetcher.py` — Reusable source adapters (`local_json`, `remote_json`, `remote_m3u`, `remote_xmltv`), channel/programme normalization, deduplication, and explicit rejection of DRM or unauthorized streams.
- `scripts/stream_validator.py` — Concurrent stream validator with retries that verifies `#EXTM3U` structure, rejects encrypted HLS/DASH manifests, and fetches actual media segment bytes rather than trusting HTTP 200 alone.
- `scripts/playlist_generator.py` — Generates TiviMate-compatible `#EXTM3U` grouped by genre and sorted by genre/language/name, plus strict M3U validation.
- `scripts/epg_generator.py` — Generates `Asia/Kolkata` (`+0530`) XMLTV aligned to active `tvg-id` values without fabricating missing programmes, plus XMLTV validation.
- `scripts/main.py` — End-to-end orchestrator with failure protection: preserves previous valid `public/` files whenever all sources fail, 0 working streams exist, or validation fails.
- `.github/workflows/daily-update.yml` — Scheduled (`0 4 * * *` in `Asia/Kolkata`), manual (`workflow_dispatch`), and push-triggered workflow deploying `public/` to GitHub Pages using official OIDC permissions (no PAT required).

---

## Source Authorization & Limitations

- Only **authorized, unencrypted** streams (`is_drm: false`, `authorized: true`) should be configured in `data/sources.json` and `data/channels.json`.
- By default, `data/channels.json` is seeded with four verified public/open-access HLS streams (Deutsche Welle English public stream and open Blender/Apple test streams) so the pipeline validates real media out of the box.
- Third-party sites that rely on DRM (Widevine/ClearKey) or short-lived CDN auth cookies (such as DTVWorld / JioTV+ streams) are **intentionally excluded** and cannot provide permanent playback in TiviMate without bypassing access controls.
- To connect your own licensed feeds, enable `remote_json`, `remote_m3u`, or `remote_xmltv` in `data/sources.json`, or set GitHub Repository Variables (`IPTV_SOURCE_JSON_URL`, `IPTV_SOURCE_M3U_URL`, `IPTV_EPG_XMLTV_URL`) and optional `IPTV_SOURCE_HEADERS_JSON` secret.

---

## Local Setup & Testing

```bash
cd IPTV-AUTOMATION
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# Run unit tests
pytest -v

# Run full synchronization & generation
python scripts/main.py --verbose
```

---

## GitHub Deployment Step-by-Step

### 1. Create the GitHub Repository
1. Sign in to GitHub and create a new repository (e.g., `iptv-automation`).
2. Set the default branch to `main`.

### 2. Upload the Project
From inside `IPTV-AUTOMATION/`:

```bash
git init -b main
git add .
git commit -m "Initial automated IPTV playlist and EPG pipeline"
git remote add origin https://github.com/USERNAME/REPOSITORY.git
git push -u origin main
```

### 3. Enable GitHub Pages
1. Open your repository on GitHub and go to **Settings → Pages**.
2. Under **Build and deployment → Source**, select **GitHub Actions** (not "Deploy from a branch").

### 4. Configure Actions Permissions
1. Go to **Settings → Actions → General**.
2. Under **Workflow permissions**, ensure **Read and write permissions** (or standard workflow-scoped permissions) are enabled; the workflow itself explicitly declares `pages: write`, `id-token: write`, and `contents: read`, so **no Personal Access Token (PAT) is needed**.

### 5. Run the Workflow Manually (`workflow_dispatch`)
1. Go to the **Actions** tab in your repository.
2. Select **Daily IPTV Playlist & EPG Update**.
3. Click **Run workflow → Run workflow** (on `main`).
4. Wait for both `build` and `deploy` jobs to turn green, then open:
   - `https://USERNAME.github.io/REPOSITORY/`
   - `https://USERNAME.github.io/REPOSITORY/playlist.m3u`
   - `https://USERNAME.github.io/REPOSITORY/epg.xml`

### 6. Check Daily Execution History
- GitHub Actions automatically runs the workflow daily around **04:00 AM IST (`Asia/Kolkata`)** (GitHub's scheduler may introduce a few minutes of queue delay at peak times).
- View every run's logs, test results, and deployment status in the **Actions** tab.
- If a source fails, the workflow fails before `deploy`, leaving your previously published `playlist.m3u` and `epg.xml` intact on GitHub Pages.

### 7. Configure TiviMate Once
1. Open **TiviMate → Settings → Playlists → Add playlist → M3U playlist**.
2. Enter your permanent M3U URL:
   `https://USERNAME.github.io/REPOSITORY/playlist.m3u`
3. Under **EPG**, verify/add your permanent EPG URL:
   `https://USERNAME.github.io/REPOSITORY/epg.xml`
4. In **Playlist settings** and **EPG settings**, set auto-update intervals (e.g., **Update on app start** or every **24 hours**). TiviMate will fetch the refreshed playlist and EPG from the same unchanged URLs automatically.
