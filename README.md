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

## Train Monitor (Any Indian Railways Train + Auto-Cached Route + Location + Live Status)

[`train_monitor.py`](train_monitor.py) works for **any 5-digit Indian Railways train number** — pass `--train <NUMBER>` (e.g. `./start_train.sh --train 12621`) and it automatically fetches & caches that train's full route (`routes/<NUMBER>.json` with stops, GPS coordinates, states, scheduled times, platforms, and run days) in one request. [`routes/22646.json`](routes/22646.json) is included as a pre-cached example.

It combines **three** sources:
1. **Cached route timetable (`routes/<TRAIN>.json`)** — auto-fetched on first run for any train number (or pre-cached with `--fetch-route <TRAIN>`).
2. **Phone location (`termux-location -p network`, every 45s, offline):**
   - **Every station reached** within `1200m`: `STATION | <Name>` (with state, platform & delay)
   - **State border crossing:** `STATE | <State>` (`Andhra Pradesh -> Telangana | Khammam (KMT)`)
   - **Periodic checkup (every 15 min):** `STATUS | <Station>` with state, speed, delay, stopped duration, and next stop ETA (auto-resets timer whenever another alert fires; configurable via `periodic_checkup_minutes` or `--checkup-minutes`, and on-demand via `--ping`)
   - **Watch double `Vol +` trigger:** open **Music** on your **GTS 2 mini** and tap **`Vol +` twice** within 6s to immediately pull & send a live status ping (restores original phone volume automatically; disable with `--no-volume-trigger`)
   - **Silent persistent speed notification (opt-in):** pass `--persistent` to pin an `--ongoing --alert-once` notification (`amazfit_train_live`) showing live speed (`km/h`), delay, station, state, and next stop without buzzing your watch (off by default)
   - **Extended stoppage (> 5 min):** `STOPPED | <N> min` (stations *and* unscheduled outer stops)
   - **Resumed moving:** `MOVING | Resumed`
   - Offline delay fallback (`actual − scheduled`) if live status is unavailable.
3. **Rotating live status & delayed timetable (round-robin across `confirmtkt` + `railyatri`, default every 30s):**
   - Artificial hourly/daily caps and the 90s floor are **disabled** (`"enable_rate_limits": false`, `"live_cache_seconds": 0`), rotating every ~30s (~60s per site). If a server explicitly responds with HTTP `429`/`Retry-After` or an anti-bot page, that provider pauses and traffic rotates cleanly to the other source.
   - Parses and saves the **full live delayed timetable** (`delayed_timetable_<TRAIN>.json`) with expected arrival/departure, delay, and platform, and adds a `Next: <Station> <ETA> (+Nm)` line to station alerts.
   - Pings `STATION | <Name>` for **every scheduled route stop** (whether reported via GPS within `1200m`, or as `arrived`/`stopped`/`departed` by live status).
   - Run `./start_train.sh --train <TRAIN> --timetable` to view the full live delayed timetable in Termux.

### Run Train Monitor
```bash
cd ~/projects/amazfit-nav-bridge

# Monitor ANY train (auto-fetches & caches routes/<NUMBER>.json on first run)
./start_train.sh --train 12621 --verbose

# Or pre-cache a route before boarding
./start_train.sh --fetch-route 12621

# View live delayed timetable for any train
./start_train.sh --train 12621 --timetable

# Send one live status checkup alert to your watch
./start_train.sh --train 12621 --ping

# Run using the default train configured in train_config.json
./start_train.sh --verbose

# Optional flags:
#   --persistent         pin silent ongoing notification with live train speed
#   --no-volume-trigger  disable double Vol+ watch trigger
#   --no-live            100% offline mode (location + cached timetable only)
#   --checkup-minutes N  change periodic checkup gap (0 to disable)
#   --simulate           run offline trip simulation
#   --check-gps          test phone location permission & fix
```

Settings live in [`train_config.json`](train_config.json):
- `train_number`: default train (e.g. `"22646"`; override anytime with `--train <NUMBER>`)
- `live_poll_interval_seconds`: `30` (rotating across `live_providers`)
- `delay_jump_minutes`: `10`, `delay_cooldown_seconds`: `900` (anti-ping-pong)
- `station_radius_meters`: `1200`, `network_stop_radius_meters`: `450`
- `extended_stop_minutes`: `5`, `stop_repeat_minutes`: `15`, `periodic_checkup_minutes`: `15`
- `alert_on_every_station`: `true`, `alert_on_state_change`: `true`, `alert_on_resume`: `true`, `alert_on_approaching`: `false`
