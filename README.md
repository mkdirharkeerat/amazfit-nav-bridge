# Amazfit Nav Bridge (Google Maps → Zepp OS)

A lightweight Termux bridge that reads Google Maps' ongoing turn-by-turn notification and sends **clean, watch-readable, throttled** alerts to your Amazfit watch through **Zepp**.

Why use this instead of forwarding Google Maps directly in Zepp?
- Avoids watch buzz spam on every small distance countdown (`450m`, `440m`, `430m`…).
- Triggers immediately on new turns/streets and at configurable distance thresholds (`1000m`, `500m`, `200m`, `100m`, `50m`, `20m`).
- Uses pure-ASCII directional labels (`<< LEFT`, `RIGHT >>`, `^ AHEAD`, `U-TURN`, `CIRCLE`, `* ARRIVE`) by default so every watch font (including **Amazfit GTS 2 mini**) displays them cleanly — with `symbols` and `emoji` options available too.
- Sends periodic distance updates every **60 seconds** (configurable) during long stretches, plus immediate alerts on new turns and key distance thresholds (`1000m`, `500m`, `200m`, `100m`, `50m`, `20m`).
- Removes the stale navigation alert automatically when navigation ends.
- Ignores non-navigation Maps prompts (reviews, timeline, photo requests, etc.).

## One-time setup

1. **Install the Termux:API Android app** from the **same source** as your Termux app (F-Droid or GitHub Releases — do not mix Play Store and F-Droid builds).
2. **Grant Notification Access to Termux:API**:
   - Android **Settings → Special app access → Notification access → Termux:API** → **ON**.
3. **Disable battery optimization** for both **Termux** and **Termux:API** so Android doesn't pause the bridge when the screen locks.
4. **Configure Zepp**:
   - Open **Zepp → Device → Notifications & Reminders → App Alerts**.
   - Turn **ON** **Termux:API**.
   - Turn **OFF** **Google Maps** (so you don't get duplicate alerts).

## Usage

```bash
cd ~/projects/amazfit-nav-bridge

# 1. Offline simulation (works even before Termux:API is set up)
./start.sh --simulate

# 2. Send a single test alert to verify your watch vibrates and shows arrows
./start.sh --test

# 3. Inspect live Google Maps notification JSON (while navigating)
./start.sh --dump

# 4. Run the live bridge (acquires wake-lock, press Ctrl+C to stop)
./start.sh
```

Useful options:
- `--dry-run` — read Google Maps and print alerts in the terminal without pushing notifications.
- `--verbose` — also log skipped updates while debugging.
- `--icon-style ascii` or `--icon-style emoji` — switch arrow style if your watch font prefers it.
- `--poll 2` — override polling interval (seconds).

## Configuration

Edit [`config.json`](config.json):
- `distance_thresholds_meters`: distances that trigger a reminder buzz (default `[1000, 500, 200, 100, 50, 20]`).
- `cooldown_seconds`: minimum gap between repeated distance reminders for the same turn.
- `periodic_update_seconds`: sends a fresh distance update on this interval (default `60` = every 1 minute; set `0` to disable).
- `icon_style`: `"ascii"` (default, best for GTS 2 mini), `"symbols"`, or `"emoji"`.
- `repost_for_buzz`: removes and reposts the notification so Zepp triggers a fresh vibration on each turn alert.
- `include_eta`: appends ETA/remaining distance line to the alert body.
- `use_wake_lock`: holds a Termux wake lock while running.

## Train Monitor (Train **22646** + Offline Timetable + GPS + Rate-Limited Live Status)

[`train_monitor.py`](train_monitor.py) combines **three** sources so you get reliable alerts even with weak signal or hidden notifications:
1. **Cached route timetable ([`routes/22646.json`](routes/22646.json))** — all **49 stops** of **22646 Ahilyanagari Express** (`TVCN → INDB`) with GPS coordinates, platforms, and scheduled timings.
2. **GPS / network location (every 30s, offline):**
   - **Every station reached** within `700m`: `STATION | <Name>` (with state, platform & delay)
   - **State border crossing:** `STATE | Telangana` (`Andhra Pradesh -> Telangana | Khammam (KMT)`)
   - **Periodic checkup (every 15 min):** `STATUS | <Station>` with state, speed, delay, stopped duration, and next stop ETA (auto-resets timer whenever another alert fires; configurable via `periodic_checkup_minutes` or `--checkup-minutes`, and on-demand via `--ping`)
   - **Watch double `Vol +` trigger:** open **Music** on your **GTS 2 mini** and tap **`Vol +` twice** within 6s to immediately pull & send a live status ping (restores original phone volume automatically; disable with `--no-volume-trigger`)
   - **Silent persistent speed notification (opt-in):** pass `--persistent` to pin an `--ongoing --alert-once` notification (`amazfit_train_live`) showing live speed (`km/h`), delay, station, state, and next stop without buzzing your watch (off by default)
   - **Extended stoppage (> 5 min):** `STOPPED | <N> min` (stations *and* unscheduled outer stops)
   - **Resumed moving:** `MOVING | Resumed`
   - Offline delay fallback (`actual − scheduled`) if live status is unavailable.
3. **Rotating live status & delayed timetable (round-robin across `confirmtkt` + `railyatri`, default every 30s):**
   - Artificial hourly/daily caps and the 90s floor are **disabled** (`"enable_rate_limits": false`, `"live_cache_seconds": 0`), rotating every ~30s (~60s per site). If a server explicitly responds with HTTP `429`/`Retry-After` or an anti-bot page, that provider pauses and traffic rotates cleanly to the other source.
   - Parses and saves the **full live delayed timetable** (`delayed_timetable.json`) with expected arrival/departure, delay, and platform, and adds a `Next: <Station> <ETA> (+Nm)` line to station alerts.
   - Pings `STATION | <Name>` for **every scheduled route stop** (whether reported via GPS within `1200m`, or as `arrived`/`stopped`/`departed` by live status).
   - Run `./start_train.sh --timetable` to view the full live delayed timetable in Termux.

### Run Train Monitor
```bash
cd ~/projects/amazfit-nav-bridge

# 1. Offline trip simulation
./start_train.sh --simulate

# 2. Check GPS/network location fix & permission
./start_train.sh --check-gps

# 3. Check live status once (respects cache & rate limits)
./start_train.sh --check-live

# 4. Send a sample station alert to your watch
./start_train.sh --test

# 5. Start live monitoring (Ctrl+C to stop)
./start_train.sh

# Optional: offline-only mode (GPS + cached timetable, zero HTTP requests)
./start_train.sh --no-live
```

Settings live in [`train_config.json`](train_config.json):
- `train_number`: `"22646"`, `route_file`: `"routes/22646.json"`
- `live_poll_interval_seconds`: `180` (hard floor `90`)
- `max_live_requests_per_hour`: `20`, `max_live_requests_per_day`: `200`
- `station_radius_meters`: `600` (works with 200m network accuracy)
- `extended_stop_minutes`: `5`, `delay_jump_minutes`: `5`, `stop_repeat_minutes`: `10`
- `alert_on_every_station`: `true`, `alert_on_resume`: `true`, `alert_on_approaching`: `false`
