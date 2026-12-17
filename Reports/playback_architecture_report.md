# DTVWorld Playback Architecture & Official Provider Integration Report

**Target Website Inspected:** `https://dtvworld.in/`  
**TV Guide Reference:** `https://dtvworld.in/tv-guide`  
**Permanent Playlist:** `https://sk0990670.github.io/dtv_live/DTV.m3u`  
**Permanent EPG:** `https://sk0990670.github.io/dtv_live/epg.xml`  
**Playlist Display Name:** `DTV`

---

## 1. Executive Summary

`https://dtvworld.in/` plays channels such as Star, Sony, Colors, and Zee inside a web browser by injecting **short-lived Akamai EdgeAuth HMAC tokens (`__hdnea__`)** and **CENC / ClearKey decryption keys (`clearkeyLicense` / `keys`)** directly into its Next.js Server-Side Rendered (SSR) HTML payloads and intercepting browser network/EME calls via custom client-side JavaScript.

Across **all 145 Star, Sony, Colors, and Zee channels** inspected on `dtvworld.in`:
- **142 channels** use **MPEG-DASH (`.mpd`)** hosted on `jiotvpllive.cdn.jio.com` (`.../WDVLive/index.mpd`) with **ClearKey DRM** and a **6-hour (`21,600s`) `__hdnea__` token**.
- **2 channels** (`Sony YAY`, `Sony Aath`) use **HLS (`.m3u8`)** hosted on `gec-007-jc.slivcdn.com` gated by a **6-hour `__hdnea__` token** (`HTTP 403 Forbidden` without token).
- **1 channel** (`Star Maa Movies HD`, ID `301978`) had no stream URL on its website page.

Because these streams are proprietary third-party JioTV+ / SonyLIV CDN feeds protected by DRM and expiring HMAC access tokens—and none of JioStar, Sony (Culver Max), or Zee (ZEEL) offer an official public IPTV/M3U API or external TiviMate DRM licensing integration—**circumventing DRM, extracting keys, harvesting `__hdnea__` cookies, or proxying those streams is not permitted and cannot deliver stable permanent playback**.

Instead, `DTV.m3u` integrates **only verified, unencrypted, publicly reusable Free-To-Air (FTA) streams** while preserving the **exact 1,006-channel TV Guide order** (`ORDER BY tv_guide_position ASC`) and documenting every restricted channel transparently in:
- [drm_compatibility_report.csv](drm_compatibility_report.csv)
- [network_availability_report.csv](network_availability_report.csv)
- `public/tv_guide_order_comparison.csv`

---

## 2. Publicly Observable Website Playback Architecture (`dtvworld.in`)

### 2.1 Frontend & API Topology
- **Web Framework:** Next.js App Router served behind Cloudflare (`x-nextjs-prerender: 1`).
- **Channel Catalog API:** `https://hotstar-vercel.vercel.app/api/channels.php?offset=<N>&limit=<M>`
  - Returns paginated JSON (`total: 1006`) with `id`, `name`, `channelNumber`, `thumbnail`, `language`, `genres`, `order` (`1..1006`), and `vendor`.
  - `https://dtvworld.in/tv-guide` pre-renders the first `5` channels (`offset=0&limit=5`) via SSR and lazy-loads subsequent pages in batches of `5` in exact `order` sequence (`1..1006`).
- **EPG API:** `https://in2.dtvworld.in/jiotv-plus/epg.php?ids=<id>&offsets=0,1,2` (returns 3-day schedule JSON).
- **Channel Playback Pages:** `https://dtvworld.in/live-tv/channel/<slug>/<channel_id>`
  - Embeds playback metadata directly into the SSR React Server Component (RSC) payload (`mpdUrl`, `clearkeyLicense`, `keys`, `keyMap`, `cookie`).

### 2.2 Browser Player Stack (`page-5d90c03e684154ce.js`, Module `4763`)
Inspecting the public Next.js player bundle reveals how `dtvworld.in` renders protected streams in Chrome/WebView:
1. **JWPlayer + Shaka Player:** Loads JWPlayer (`https://content.jwplatform.com/libraries/SAHhwvZq.js`) with Shaka Player handling MPEG-DASH `.mpd` manifests.
2. **Fetch & XHR Token Injection:** Module `4763` monkey-patches `window.fetch` and `XMLHttpRequest.prototype.open` so any request matching `.mpd`, `.m4s`, `.m3u8`, `.ts`, or `jio` automatically appends `?__hdnea__=...` (where `exp - st = 21600` seconds = 6 hours). Without this token, `jiotvpllive.cdn.jio.com` immediately returns **`HTTP 403 Forbidden`**.
3. **EME / ClearKey Interception:** Module `4763` hooks `window.shaka.Player.prototype.configure` (injecting `drm.clearKeys`) and patches `window.MediaKeySession.prototype.update` (appending base64url-encoded `kty: "oct"` ClearKey entries into the browser's Encrypted Media Extensions session).

---

## 3. Star, Sony, Colors, and Zee Findings

| Network Family | Total in TV Guide | Media Format on Website | CDN Hosts | DRM / Token Mechanism | Official Public IPTV API? | Playable Unencrypted FTA in `DTV.m3u` |
|---|---:|---|---|---|---|---:|
| **Star** | 59 | 58 MPEG-DASH (`.mpd`), 1 None | `jiotvpllive.cdn.jio.com` | ClearKey DRM + 6h `__hdnea__` | No | **4** (`Star Pravah HD`, `Star Jalsha HD`, `Star Maa HD`, `Star Maa Movies HD`) |
| **Sony** | 20 | 18 MPEG-DASH (`.mpd`), 2 HLS (`.m3u8`) | `jiotvpllive.cdn.jio.com` (18), `gec-007-jc.slivcdn.com` (2) | 18 ClearKey + `__hdnea__`; 2 `__hdnea__` only (`Sony YAY`, `Sony Aath`) | No | **3** (`Sony Entertainment Television HD`, `Sony Max`, `Sony Aath`) |
| **Colors** | 22 | 22 MPEG-DASH (`.mpd`) | `jiotvpllive.cdn.jio.com` | ClearKey DRM + 6h `__hdnea__` | No | **8** (`Colors`, `Colors Cineplex`, `Colors Marathi HD`, `Colors Tamil HD`, `Colors Kannada HD`, `Colors Super`, `Colors Gujarati`, `Colors Rishtey Americas`) |
| **Zee** | 44 | 44 MPEG-DASH (`.mpd`) | `jiotvpllive.cdn.jio.com` | ClearKey DRM + 6h `__hdnea__` | No | **18** (`Zee Cinema HD`, `Zee News`, `Zee Bharat`, `Zee Business`, `Zee Marathi HD`, `Zee Bangla HD`, `Zee Kannada HD`, regional news) |

---

## 4. Official Provider Licensing & TiviMate Compatibility Analysis

1. **Do JioStar (Star/Colors), SonyLIV (Culver Max), or ZEE5 (ZEEL) offer an official IPTV/M3U API?**
   - **No.** All three operate closed commercial OTT/broadcast ecosystems. Their official live TV feeds require proprietary subscriber apps/websites with Widevine, FairPlay, or PlayReady DRM and authenticated user sessions.
2. **Are external IPTV players like TiviMate officially permitted or supported for those DRM feeds?**
   - **No.** TiviMate is an M3U/Xtream/XMLTV player only; it does not include official JioStar/SonyLIV/ZEE5 login or DRM licensing integrations.
   - Even where TiviMate supports `#KODIPROP:inputstream.adaptive.license_type=clearkey` on Android ExoPlayer for self-hosted/licensed ClearKey streams, **using ClearKey keys or rotating 6-hour `__hdnea__` tokens scraped from `dtvworld.in` is unauthorized and technically brittle** (tokens expire every 6 hours while TiviMate refreshes playlists daily).
3. **Required Player for Official Paid Channels:**
   - Official certified apps (**JioHotstar / JioTV**, **SonyLIV**, **ZEE5**, or licensed DTH/cable operator apps).

---

## 5. Implemented TV Guide Order, Clean Naming & Grouping

- **Persistent TV Guide Order (`data/tv_guide_db.json` + `order_channels_by_tv_guide()`):**
  - Stores `tv_guide_position` (`1..1006`) for every TV Guide channel and maintains those positions across daily updates (`ORDER BY tv_guide_position ASC`).
  - Verified against `https://dtvworld.in/tv-guide` SSR initial sequence and paginated `channels.php` (`total: 1006`).
- **Clean Channel Names:**
  - Technical resolution tags (`2160p`, `1080p`, `1080i`, `720p`, `576p`, `480p`, `396p`, `4K`) and source tags (`[Geo-blocked]`) are stripped from display names (`tvg-name` and `#EXTINF` title), while verified stream resolutions are preserved internally in `public/validation_report.json` and `public/tv_guide_order_comparison.csv`.
- **TiviMate Group Behavior (`group-title`):**
  - TiviMate parses `group-title="HD;Entertainment;Hindi"` as one literal group string rather than splitting on `;`.
  - To preserve channel uniqueness in `DTV.m3u` (no duplicate channel entries), each channel is assigned one canonical genre group, and separate convenience playlists are published under `public/playlists/hd.m3u`, `public/playlists/genres/*.m3u`, and `public/playlists/languages/*.m3u` (plus `public/test_multigroup.m3u` for device testing).
