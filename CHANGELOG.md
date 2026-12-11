# Changelog

All notable changes to Stonies are documented here, newest first.

---

## 2026-12-11 — Speakers play first time, and switching no longer stops the old one

The Stonies player shuts itself down when its last connection from the box closes. Google's standard player doesn't, which is why both problems started when the Stonies player began working (29 Sep).

### Fixed
- The first play on a speaker the box wasn't already watching only bonged: the box disconnected straight after starting playback, before the cast monitor had connected. The monitor now takes over the connection the play was sent on, so the player is never left without one (and there's one speaker search instead of two)
- Playing on a different speaker stopped the one already playing. The old speaker now keeps playing: the box keeps its connection open, without tracking it, until it finishes, is stopped, switches app or drops off the network (at most 3 speakers at once)

---

## 2026-10-06 — Radio and podcast stickers

### Added
- **Radio stations** — add a station by searching for it by name or pasting a stream link; its sticker plays it live. The box checks the address plays first, and follows `.pls` / `.m3u` playlists to the real stream
- **Podcasts** — add one by searching for it by name or pasting its feed link. Each podcast plays either **the newest episode** or **episodes in order** (starting from the first, moving on after each finishes), switchable from its sheet. The place in an episode is saved, like stories
- Episodes play straight from the podcast's site, so nothing is downloaded. Episode lists are cached on the box and refreshed in the background, so taps don't wait for big feeds, and the saved list is used if a feed is down
- **Play on this phone** for radio and podcasts: stations play live; podcasts play the episode the box picks (new read-only `GET /api/songs/<id>/episode`)
- A **Radio & podcasts** tab in the library, which appears once there's one to show
- New endpoints: `GET /api/find/radio`, `GET /api/find/podcasts`, `POST /api/streams/check`; `POST /api/songs` accepts `radio` and `podcast`; `PATCH /api/songs/<id>` accepts `episode_mode`

### Changed
- Stickers and the app now start playback through one shared function (`start_playback`), so every kind of item plays the same way from either

---

## 2026-10-05 — New mobile-first app

A complete redesign of the web app for phones. The old screen had 324 buttons on one page, 323 of them smaller than a fingertip (under 44px), including a Delete button on every row.

### Added
- **Covers for existing songs** — ⋮ menu → Add cover / Change cover (photo or image, shrunk to 600px on the phone), backed by a new `POST /api/songs/<id>/image`. The add screen shrinks covers too. `tools/upload_covers.py` bulk-uploads a folder of pictures, matching file names to song names.
- **New look, built for phones** — every button is at least 44px; one play button per row, and rarely used actions moved into a ⋮ menu
- **Tap a chapter to play it** — chapters are listed by name; the playing chapter and saved place are highlighted
- **Now playing card** — stop, plus one-tap speaker and bedtime chips
- **Speaker picker** — every speaker on the Wi-Fi plus "This phone"
- **Rename chapters** — from the ⋮ menu (the rename API now also accepts `chapter_names`)
- **"Is it working?" screen** — Wi-Fi strength, sticker reader, speaker found, cast player, storage and updates
- **Wi-Fi strength** — new read-only `GET /api/wifi`; plus `GET /api/box` for the box's name
- **"Box isn't answering" screen** — appears when the box stops responding, with steps to try, and clears itself
- **Activity timeline** — plain-English history, technical log on request
- **Add flow** — Story / Album / Song, folder or file picker, chapter-name check, take a photo of the cover, upload progress
- **Add to home screen** — manifest and icons; full-screen from an icon on iPhone, a shortcut on Android (a full Android install needs https)
- Bundled fonts and styles, so the app no longer loads anything from the internet (Bulma from a CDN is gone)

### Changed
- "Offline mode" is now **Quiet mode** and lives in Settings
- The Logs page is now **Activity** (`/log` redirects there)

### Fixed
- **The speaker picker could show "This phone" selected** while a speaker was playing. "This phone" was a remembered per-phone mode that quietly made every play button play on the phone. It's gone: the picker only chooses the box's speaker (used by stickers and the app), and phones forget any saved choice. To listen on a phone, use a song's ⋮ menu → Play on this phone.
- **Long titles were cut off on phones** — 24 titles start "Ladybird Audio Adventures - …", so every one showed as "Ladybird Audio Adven…". When several titles share a series start ("Series - Name", "Series: Name", or a run of spaces where a file name's dash was removed, like "Ladybird   Outer Space"), rows show the series on its own small line above the distinctive name, with the chapters and saved place underneath. Cover initials use the name. Titles can also use two lines before being shortened.
- **Two ✕ buttons in the search box** — the browser's own clear button is hidden; ours stays.
- **Playing from a story left the sheet open** over the now-playing card. Play, Resume and tapping a chapter now close the sheet and scroll to the top, where the card shows "Starting on…" and then what's playing.
- **Sheets hid under the phone's address bar** — the story sheet was sized with `vh`, which ignores a showing address bar, so its top slid underneath. Sheets now fit the visible screen (`dvh`), the page behind stays still while a sheet is open (so the bar stops popping in and out), and you can swipe a sheet down by its handle or title to close it.
- **Cancelling a sticker write deleted the song and its audio**, including existing songs being re-written. Cancel now only stops writing; the song always stays.
- **Chapter names could land on the wrong file** when uploading, because the app and the box sorted file names differently. The app now sorts exactly as the box does.
- `activity.log`, `images/` and `music_import/` are now git-ignored

---

## 2026-09-29 — Cast receiver fixes

### Added
- **Cast Player setting** — Settings → 📺 Cast Player switches between the **Stonies player** (custom receiver) and **Google's standard player**, instead of editing `cast_app_id` in `config.json`. A custom app ID set in `config.json` still works and shows as a custom receiver.

### Fixed
- Install docs pointed at `stonies/projects/stonies/`; a fresh clone puts the app at `stonies/`, so `setup.sh` is at `stonies/setup.sh`.
- **Single tracks failed to cast** with *"play_media() got an unexpected keyword argument 'app_id'"* whenever the custom receiver was configured (the default). pychromecast's `play_media` has never had an `app_id` argument; tracks now open the Stonies receiver first and then play, the same way audiobooks do.
- **Receiver position broadcasts** — the receiver called `broadcastStatus` on the wrong object, so it would never have sent position updates. It now calls it on the player manager every 30 s during playback.
- **Playback no longer depends on the custom receiver** — if a speaker won't open it (for example, an unpublished app on a speaker that isn't a registered test device), Stonies logs it and falls back to Google's standard player instead of failing the cast.
- Single tracks are sent as buffered music (not a live stream), so screens show a progress bar and the track title and cover art, like audiobook chapters.

---

## 2026-07-14 — Long-run reliability

Fixes for the "works for a week, then needs a reboot" class of failures: leaked Chromecast connections slowly exhausting the process, and a wedged NFC reader staying dead until power cycle.

### Fixed
- **Chromecast connection leak** — when the speaker connection dropped (speaker reboot, Wi-Fi blip), the monitor abandoned the connection without closing it; pychromecast then retried it forever in a background thread. These orphaned threads accumulated over days until the whole web app stopped responding. Dropped connections are now properly disconnected on the monitor thread.
- **Discovery (zeroconf) leak** — every cast operation created a fresh discovery browser (~5 threads + multicast sockets) that leaked whenever connecting to the speaker failed. All speaker lookups now go through a single `find_cast()` helper that always stops discovery, even on failure, and bounds connection retries.
- **Corrupt `songs.json` no longer destroys the library** — a corrupt file (e.g. after a power cut mid-write) used to be treated as an empty library and regenerated with brand-new song IDs, silently orphaning every written NFC tag. It is now reported as an error and left untouched.
- **Sync could hang forever** — peer downloads had no timeout; a peer disappearing mid-transfer left the sync job stuck on "running" until the next restart.

### Added
- **Self-healing NFC daemon** — on repeated reader errors the daemon now re-configures the PN532, then rebuilds the I2C bus from scratch, and as a last resort exits so systemd restarts the service clean. Previously a wedged reader/bus was retried with the same dead handle forever and stayed down until reboot.
- **NFC heartbeat watchdog** — restarts the service if the NFC loop hangs inside an I2C call (a failure mode the retry loop can't see).
- **Atomic JSON writes** (`storage.py`) — `songs.json` and `config.json` are written via temp-file-and-rename so they can never be left half-written by a power cut.
- **Activity log cap** — `activity.log` is trimmed to its most recent lines once it passes 1 MB, instead of growing forever.
- **Release channels** — Settings → Release Channel chooses **Stable** (follows `main`) or **Beta** (follows `beta`). Update checks, the update button, and `update.sh` all follow the chosen channel; switching channels — including downgrading beta → stable — is just another one-click update. The settings modal also shows the exact version the device is running.
- **One-click updates from the UI** — the update badge is now an **⬆️ Update now** button. It pulls the latest code, installs new Python packages into the venv, then exits so systemd restarts the service on the new code — no SSH or sudo needed. If an update would change the systemd service file (which does need sudo), the UI detects this and tells you to run `update.sh` instead.
- **`update.sh`** — one-command updater for existing installs: pulls the latest code, installs new Python packages, refreshes the systemd service file if it changed, and restarts. Previously new dependencies and service changes only reached fresh installs via `setup.sh`.
- **`requirements.txt`** — single source of truth for Python dependencies, used by both `setup.sh` and `update.sh`.
- README: *Reliability* and *Updating* sections, plus an I2C clock-stretching troubleshooting note for flaky readers.

### Changed
- Server now runs under **waitress** (bounded thread pool) instead of the Flask dev server; falls back to the dev server if waitress isn't installed.
- systemd unit waits for `network-online.target` so the service can't start before the Pi has an IP.
- `pychromecast` pinned to the tested major range in `setup.sh`; `waitress` added to dependencies.
- Audiobook position saves throttled from every 30 s to every 60 s to halve SD-card writes during playback.
- Repeated NFC errors log once to the activity feed instead of once per second.
- Removed dead code: the never-started fallback position tracker thread and an unused event in `NFCState`.

---

## 2026-03-24 — On-device player bar

### Added
- Fixed bottom player bar for on-device (browser) playback — always visible, even when scrolled
- Scrubber with live seek and elapsed / total time display
- Previous and next chapter buttons for audiobooks
- Expandable chapter panel in the player bar — tap any chapter to jump to it
- Player bar persists across page navigation (Home ↔ Logs) using a shared Vue store (`playerStore.js`)
- NFC tap debounce — rapid re-taps of the same sticker are ignored

### Changed
- Player bar extracted into a self-contained `LocalPlayerBar.vue` component that owns its own `Audio` element — `Home.vue` now just passes a play request and listens for a `stopped` event
- Disk free/total space shown in the footer

---

## 2026-03-20 — On-device playback

### Added
- Play any track or audiobook directly in the browser without needing a Chromecast speaker
- Resume audiobooks from saved position when playing on-device
- Per-chapter play buttons in the audiobook chapter list for on-device playback

---

## 2026-03-19 — Device sync & UI refresh

### Added
- **Device sync** — pull songs from another Stonies device on the same network; enter a `.local` hostname, preview what's missing, and pull in one click
- Sync progress bar with per-song status during transfer

### Changed
- Nav bar redesigned with a custom SVG Stonies logo
- NFC daemon heartbeat moved into the nav bar (replaces the old inline activity bar)
- Hero banner removed to reduce clutter

---

## 2026-03-18 — Vite frontend & activity log

### Added
- Dedicated **Logs page** (`/log`) showing a live feed of every NFC tap, cast event, chapter advance, and position save
- Vue Router with two routes: Home (`/`) and Logs (`/log`)

### Changed
- Frontend migrated from a single `index.html` (Vue CDN) to a proper **Vite + Vue 3 SPA** with a build step
  - Source lives in `frontend/src/`; built output in `frontend/dist/` (committed to git)
  - Pi needs no Node.js installed — `git pull` is enough to update
- Cast monitor rewritten as an event-driven listener (previously polled Chromecast every 60 s); saves audiobook position every 30 s during playback
- Mobile layout fixes throughout

### Fixed
- Cast monitor reconnect loop under certain network conditions
- NFC daemon no longer dies on transient I2C errors
- Chromecast thread leak on repeated play calls
- `stop_discovery` called before cast connection was established

---

## 2026-03-13 — Quality of life

### Added
- **Update badge** in the settings bar when commits are available on `origin/main`
- Ability to **clear a saved audiobook position** to restart from the beginning

### Fixed
- Mobile layout overflow caused by song action buttons wrapping incorrectly

---

## 2026-03-11 — Robustness & local images

### Added
- Cover images are now hosted locally on the Pi and served over HTTP (no external URLs needed)
- NFC write timeout — write mode cancels automatically if no sticker is tapped within 60 s
- Guards against casting while in offline mode

### Fixed
- Chromecast startup bong no longer plays when Stonies connects to cast

---

## 2026-03-10 — System dependencies

### Added
- `i2c-tools` added as a required system dependency in `setup.sh`

---

## 2026-03-04 — Audiobooks, sleep timer & polish

### Added
- **Audiobook support** — upload a folder of chapter files; they are queued as a playlist in filename order
- **Resume** — audiobook position (chapter + timestamp) is saved every 30 s and resumed on the next tap
- **Per-chapter play** — tap any chapter in the expanded list to cast from that point
- **Scan Imports** — drop files into `music_import/` on the Pi and import them without using the upload form
- **Bedtime sleep timer** — stops playback automatically after a configurable duration if started after a set time
- **Stop playback** button in the now-playing bar
- **Inline rename** — rename any song or audiobook directly in the library row
- **Search / filter** — filter the library by song name or chapter title
- **Rich Chromecast metadata** — title, chapter number, album name, and cover art sent to the speaker
- **NFC activity log** (inline, later moved to its own page)
- **Sticky now-playing bar** showing current track, chapter, and playback position
- Speaker and sleep timer settings moved into a modal

### Fixed
- Playback status endpoint crashing due to a zeroconf race condition

---

## 2026-03-03 — Initial release

### Added
- NFC daemon reading NTAG stickers via PN532 over I2C
- Flask REST API serving audio files and handling cast operations
- Vue 3 (CDN) single-page UI — discover speakers, list tracks, play, stop
- Single track upload (`.mp3` / `.m4a`)
- NFC write on upload flow
- Re-tag existing songs
- Offline mode
- Bedtime sleep timer (early version)
- `setup.sh` one-shot install script for a fresh Raspberry Pi
- `INSTALL.md` manual setup guide
