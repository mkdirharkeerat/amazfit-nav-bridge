#!/usr/bin/env python3
"""Hybrid Indian Train Monitor (Where Is My Train + GPS) -> Termux -> Zepp -> Amazfit GTS 2 mini."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import gzip
import json
import math
from pathlib import Path
import random
import re
import signal
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from nav_bridge import (
    FormattedAlert,
    TermuxAPIError,
    TermuxClient,
    clean_whitespace,
    truncate,
)

DEFAULT_CONFIG_PATH = Path(__file__).with_name("train_config.json")
ROUTES_DIR = Path(__file__).with_name("routes")
DEFAULT_RATE_STATE_PATH = Path(__file__).with_name("live_rate_state.json")
DEFAULT_DELAYED_TIMETABLE_PATH = Path(__file__).with_name("delayed_timetable.json")

MIN_LIVE_POLL_FLOOR_SECONDS = 5.0

DEFAULT_CONFIG: dict[str, Any] = {
    "train_number": "22646",
    "route_file": "routes/22646.json",
    "delayed_timetable_file": "delayed_timetable.json",
    "enable_live_status": True,
    "enable_rate_limits": False,
    "live_providers": ["confirmtkt", "railyatri"],
    "live_poll_interval_seconds": 30,
    "live_jitter_seconds": 3,
    "live_timeout_seconds": 15,
    "live_cache_seconds": 0,
    "max_live_requests_per_hour": 0,
    "max_live_requests_per_day": 0,
    "max_provider_requests_per_hour": 0,
    "max_provider_requests_per_day": 0,
    "max_consecutive_failures": 5,
    "max_backoff_seconds": 300,
    "circuit_breaker_cooldown_seconds": 300,
    "rate_state_file": "live_rate_state.json",
    "enable_notifications": False,
    "poll_interval_seconds": 15,
    "gps_interval_seconds": 45,
    "command_timeout_seconds": 12,
    "gps_timeout_seconds": 25,
    "station_radius_meters": 1200,
    "extended_stop_minutes": 5,
    "stop_repeat_minutes": 15,
    "stop_radius_meters": 200,
    "network_stop_radius_meters": 450,
    "max_gps_accuracy_meters": 800,
    "delay_jump_minutes": 10,
    "delay_cooldown_seconds": 900,
    "periodic_checkup_minutes": 15,
    "enable_volume_trigger": True,
    "volume_poll_interval_seconds": 2.0,
    "volume_trigger_window_seconds": 6.0,
    "volume_trigger_cooldown_seconds": 15.0,
    "restore_volume_after_trigger": True,
    "alert_on_every_station": True,
    "alert_on_state_change": True,
    "alert_on_approaching": False,
    "alert_on_resume": True,
    "alert_on_back_on_time": True,
    "gps_providers": ["network"],
    "repost_for_buzz": True,
    "combine_title_into_content": True,
    "enable_persistent_notification": False,
    "persistent_notification_id": "amazfit_train_live",
    "notification_id": "amazfit_train",
    "notification_priority": "high",
    "vibrate_phone_pattern": "",
    "sound_on_phone": False,
    "use_wake_lock": True,
    "max_title_length": 40,
    "max_content_length": 160,
    "packages": ["com.whereismytrain.android"],
}

NON_LIVE_PHRASES = (
    "rate us",
    "rate the app",
    "update available",
    "pnr status",
    "book tickets",
    "book now",
    "special offer",
    "cashback",
    "discount",
    "feedback",
    "share app",
)

DELAY_HR_MIN_RE = re.compile(
    r"(?:delay(?:ed)?\s*(?:by)?\s*|late\s*(?:by)?\s*|\+?\s*)"
    r"(?P<hours>\d+)\s*(?:hr|hrs|h|hour|hours)\s*"
    r"(?:(?P<mins>\d+)\s*(?:min|mins|m|minute|minutes))?",
    re.IGNORECASE,
)

DELAY_MIN_RE = re.compile(
    r"(?:(?:delay(?:ed)?\s*(?:by)?\s*|late\s*(?:by)?\s*)(?P<mins_a>\d+)\s*(?:min|mins|m|minute|minutes)?"
    r"|(?P<mins_b>\d+)\s*(?:min|mins|m|minute|minutes)\s*(?:late|delay(?:ed)?))",
    re.IGNORECASE,
)

DELAY_EARLY_RE = re.compile(r"\b(?:on\s*time|right\s*time|no\s*delay|before\s*time|early)\b", re.IGNORECASE)

PLATFORM_RE = re.compile(r"\b(?:PF|Platform)\s*#?\s*([A-Za-z0-9-]+)", re.IGNORECASE)

DISTANCE_KM_RE = re.compile(r"(?P<val>\d+(?:[.,]\d+)?)\s*km\b", re.IGNORECASE)

STATION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("arrived", re.compile(r"\b(?:arrived\s+at|reached|at\s+platform\s+of|halted\s+at|stopped\s+at|at)\s+(?P<station>[A-Za-z][A-Za-z0-9 .\-()'&/]+)", re.IGNORECASE)),
    ("departed", re.compile(r"\b(?:departed\s+from|departed|left|crossed|passed)\s+(?P<station>[A-Za-z][A-Za-z0-9 .\-()'&/]+)", re.IGNORECASE)),
    ("approaching", re.compile(r"(?:\b(?:arriving\s+at|approaching|reaching|next\s*(?:station|stop)?\s*[:\-]?)|\bkm\s+to)\s+(?P<station>[A-Za-z][A-Za-z0-9 .\-()'&/]+)", re.IGNORECASE)),
]

TRAILING_STATION_NOISE_RE = re.compile(
    r"\s*(?:\bPF\s*#?\s*\w+|\bPlatform\s*#?\s*\w+|\bin\s+\d+\s*(?:hr|h|min|m)\b|\b(?:late|delay(?:ed)?|on\s*time|right\s*time|dep|arr|eta|exp)\b.*).*$",
    re.IGNORECASE,
)

STATION_SPLIT_RE = re.compile(r"\s*[·•|—–,]\s*")


@dataclass(frozen=True)
class TrainStatus:
    state: str  # arrived | approaching | departed | stopped | running
    station: str | None
    station_key: str | None
    delay_minutes: int | None
    platform: str | None
    distance_km: float | None
    raw_title: str
    raw_content: str


@dataclass(frozen=True)
class GPSFix:
    latitude: float
    longitude: float
    accuracy: float | None
    provider: str
    timestamp: float
    speed_mps: float | None = None


@dataclass(frozen=True)
class TimetableEntry:
    station: str
    code: str | None
    expected_arr: str | None
    expected_dep: str | None
    delay_minutes: int | None
    platform: str | None = None
    distance_km: float | None = None
    day: int | None = None

    @property
    def station_key(self) -> str:
        return _normalize_station_key(self.station) or (self.code.lower() if self.code else "")


@dataclass(frozen=True)
class RouteStation:
    seq: int
    code: str
    name: str
    distance_km: int
    platform: str | None
    sch_arr: str | None
    sch_arr_day: int
    sch_dep: str | None
    lat: float | None
    lon: float | None
    state: str | None = None

    @property
    def station_key(self) -> str:
        return _normalize_station_key(self.name) or self.code.lower()

    @property
    def confirmtkt_slug(self) -> str:
        clean_name = re.sub(r"[^A-Za-z0-9]+", "-", self.name).strip("-")
        return f"{clean_name}-{self.code}"


class RouteTimetable:
    """Cached local timetable with coordinates for offline station & delay matching."""

    def __init__(
        self,
        train_number: str,
        train_name: str,
        stations: list[RouteStation],
        run_days: list[str] | None = None,
    ) -> None:
        self.train_number = train_number
        self.train_name = train_name
        self.stations = stations
        self.run_days = [d[:3].title() for d in (run_days or [])]

    @classmethod
    def from_file(cls, path: Path) -> "RouteTimetable | None":
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        stations: list[RouteStation] = []
        for s in data.get("stations", []):
            stations.append(
                RouteStation(
                    seq=int(s.get("seq", len(stations) + 1)),
                    code=str(s.get("code", "")).strip().upper(),
                    name=str(s.get("name", "")).strip(),
                    distance_km=int(s.get("distance_km", 0)),
                    platform=str(s["platform"]).strip() if s.get("platform") else None,
                    sch_arr=str(s["sch_arr"]).strip() if s.get("sch_arr") else None,
                    sch_arr_day=int(s.get("sch_arr_day") or s.get("sch_dep_day") or 1),
                    sch_dep=str(s["sch_dep"]).strip() if s.get("sch_dep") else None,
                    lat=float(s["lat"]) if s.get("lat") is not None else None,
                    lon=float(s["lon"]) if s.get("lon") is not None else None,
                    state=str(s["state"]).strip() if s.get("state") else None,
                )
            )
        return cls(
            train_number=str(data.get("train_number", "")),
            train_name=str(data.get("train_name", "")),
            stations=stations,
            run_days=list(data.get("run_days") or []),
        )

    def estimate_start_day_offset(self, now_dt: datetime | None = None) -> int:
        """Return how many days ago the current train run departed (0=today, 1=yesterday, 2=2 days ago)."""
        if not self.run_days:
            return 0
        now = now_dt or datetime.now()
        weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        for days_ago in (0, 1, 2):
            cand = weekdays[(now.weekday() - days_ago) % 7]
            if cand in self.run_days:
                return days_ago
        return 0

    def estimate_current_station(self, now_dt: datetime | None = None) -> RouteStation | None:
        """Pick the most likely scheduled station right now using run_days and day/time."""
        if not self.stations:
            return None
        now = now_dt or datetime.now()
        target_day = self.estimate_start_day_offset(now) + 1
        now_mins = now.hour * 60 + now.minute
        best: tuple[int, RouteStation] | None = None
        for s in self.stations:
            if s.sch_arr_day != target_day:
                continue
            hm = s.sch_arr or s.sch_dep
            if not hm or ":" not in hm:
                continue
            try:
                hh, mm = (int(p) for p in hm.split(":", 1))
            except ValueError:
                continue
            s_mins = hh * 60 + mm
            diff = abs(now_mins - s_mins)
            if best is None or diff < best[0]:
                best = (diff, s)
        return best[1] if best is not None else self.stations[0]

    def find_nearest(self, lat: float, lon: float) -> tuple[RouteStation, float] | None:
        best: tuple[RouteStation, float] | None = None
        for s in self.stations:
            if s.lat is None or s.lon is None:
                continue
            d = haversine_meters(lat, lon, s.lat, s.lon)
            if best is None or d < best[1]:
                best = (s, d)
        return best

    def find_nearby_station(self, lat: float, lon: float, radius_m: float) -> tuple[RouteStation, float] | None:
        nearest = self.find_nearest(lat, lon)
        if nearest is None or nearest[1] > radius_m:
            return None
        return nearest

    def find_station_by_key(self, station_key: str | None) -> RouteStation | None:
        if not station_key:
            return None
        for s in self.stations:
            if s.station_key == station_key or s.code.lower() == station_key:
                return s
        return None

    def state_for_station_key(self, station_key: str | None) -> str | None:
        found = self.find_station_by_key(station_key)
        return found.state if found is not None else None

    def estimate_delay_minutes(self, station: RouteStation, now_dt: datetime | None = None) -> int | None:
        """Estimate delay by comparing actual local time against scheduled arrival (wrapped to [-12h, +12h])."""
        target_hm = station.sch_arr or station.sch_dep
        if not target_hm or ":" not in target_hm:
            return None
        now = now_dt or datetime.now()
        try:
            hh, mm = (int(p) for p in target_hm.split(":", 1))
        except ValueError:
            return None
        sch_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        diff_min = int(round((now - sch_dt).total_seconds() / 60.0))
        while diff_min < -720:
            diff_min += 1440
        while diff_min > 720:
            diff_min -= 1440
        return max(0, diff_min)


ANTI_BOT_MARKERS = (
    "cf-turnstile",
    "verify you are human",
    "g-recaptcha",
    "hcaptcha",
    "captcha",
    "access denied",
)


def parse_retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    raw = value.strip()
    if raw.isdigit():
        return float(raw)
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            return None
        return max(0.0, dt.timestamp() - time.time())
    except (TypeError, ValueError, IndexError):
        return None


def parse_confirmtkt_bundle(html: str) -> tuple[TrainStatus | None, list[TimetableEntry]]:
    """Parse ConfirmTkt plain-HTML live status and full delayed timetable rows."""
    if not html:
        return None, []
    cleaned = re.sub(r"<select.*?</select>", " ", html, flags=re.S | re.I)
    cleaned = re.sub(r"<script.*?</script>|<style.*?</style>", " ", cleaned, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " | ", cleaned)
    text = re.sub(r"(?:\s*\|\s*)+", " | ", text)

    state = "running"
    banner_station: str | None = None
    banner_match = re.search(
        r"Train\s+(departed\s+from|arrived\s+at|halted\s+at|stopped\s+at|at|crossed|passed|yet\s+to\s+start(?:\s+from)?)\s*([^|,]+)?",
        text,
        re.IGNORECASE,
    )
    if banner_match:
        verb = banner_match.group(1).lower()
        st_raw = clean_whitespace(banner_match.group(2) or "")
        if "arrived" in verb or verb == "at":
            state = "arrived"
        elif "halted" in verb or "stopped" in verb:
            state = "stopped"
        elif "departed" in verb or "crossed" in verb or "passed" in verb:
            state = "departed"
        else:
            state = "running"
        if st_raw and len(st_raw) >= 2 and "last updated" not in st_raw.lower():
            banner_station = st_raw.title() if st_raw.isupper() else st_raw

    row_pattern = re.compile(
        r"\|\s*([A-Za-z][A-Za-z0-9 .\-()&]{1,40}?)\s*\|\s*"
        r"(Right Time|On Time|Delay by [^|]+|Early by [^|]+|Late by [^|]+)\s*\|\s*"
        r"Day\s*(\d+)\s*\|\s*\d{1,2}-[A-Za-z]{3}\s*\|\s*"
        r"(Source|\d{2}:\d{2}|--)\s*\|\s*"
        r"(Destination|\d{2}:\d{2}|--)\s*\|\s*"
        r"([^|]+?)(?=\s*\|)",
        re.IGNORECASE,
    )
    entries: list[TimetableEntry] = []
    for st_name, delay_str, day_str, arr_str, dep_str, _delay_str2 in row_pattern.findall(text):
        st_clean = clean_whitespace(st_name)
        st_fmt = st_clean.title() if st_clean.isupper() else st_clean
        arr_val = arr_str if re.fullmatch(r"\d{2}:\d{2}", arr_str) else None
        dep_val = dep_str if re.fullmatch(r"\d{2}:\d{2}", dep_str) else None
        entries.append(
            TimetableEntry(
                station=st_fmt,
                code=None,
                expected_arr=arr_val,
                expected_dep=dep_val,
                delay_minutes=parse_delay_minutes(delay_str),
                day=int(day_str),
            )
        )

    if not banner_station and not entries:
        return None, []

    delay_minutes: int | None = None
    if banner_station:
        b_key = _normalize_station_key(banner_station)
        for entry in entries:
            if entry.station_key == b_key and entry.delay_minutes is not None:
                delay_minutes = entry.delay_minutes
                break
    if delay_minutes is None and entries:
        for entry in reversed(entries):
            if entry.delay_minutes is not None:
                delay_minutes = entry.delay_minutes
                break

    if banner_station is None and entries:
        banner_station = entries[-1].station

    raw_title = f"{state.title()} {banner_station or ''}".strip()
    raw_content = "On time" if delay_minutes == 0 else (f"Delay by {delay_minutes} min" if delay_minutes else "")
    status = TrainStatus(
        state=state,
        station=banner_station,
        station_key=_normalize_station_key(banner_station),
        delay_minutes=delay_minutes,
        platform=None,
        distance_km=None,
        raw_title=raw_title,
        raw_content=raw_content,
    )
    return status, entries


def parse_confirmtkt_html(html: str) -> TrainStatus | None:
    """Parse ConfirmTkt plain-HTML live running status page."""
    status, _entries = parse_confirmtkt_bundle(html)
    return status


def parse_railyatri_bundle(html: str) -> tuple[TrainStatus | None, list[TimetableEntry]]:
    """Parse RailYatri __NEXT_DATA__ live status JSON and full delayed timetable."""
    if not html:
        return None, []
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return None, []
    try:
        payload = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None, []
    lts = payload.get("props", {}).get("pageProps", {}).get("ltsData")
    if not isinstance(lts, dict) or not lts.get("success"):
        return None, []

    entries: list[TimetableEntry] = []
    for bucket in ("previous_stations", "upcoming_stations"):
        raw_list = lts.get(bucket)
        if not isinstance(raw_list, list):
            continue
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            name_raw = str(item.get("station_name") or "").replace("~", "").strip()
            code_raw = str(item.get("station_code") or "").strip().upper()
            if not name_raw or not code_raw:
                continue
            name_fmt = name_raw.title() if name_raw.isupper() else name_raw
            eta = str(item.get("eta") or "").strip() or None
            etd = str(item.get("etd") or "").strip() or None
            if eta and not re.fullmatch(r"\d{2}:\d{2}", eta):
                eta = None
            if etd and not re.fullmatch(r"\d{2}:\d{2}", etd):
                etd = None
            delay_raw = item.get("arrival_delay")
            delay_min = max(0, int(delay_raw)) if isinstance(delay_raw, (int, float)) else None
            pf_raw = item.get("platform_number")
            pf = f"PF {pf_raw}" if pf_raw not in (None, "", 0, "0") else None
            dist_raw = item.get("distance_from_source")
            dist_km = float(dist_raw) if isinstance(dist_raw, (int, float)) else None
            day_raw = item.get("a_day")
            day_num = int(day_raw) + 1 if isinstance(day_raw, (int, float)) else None
            entries.append(
                TimetableEntry(
                    station=name_fmt,
                    code=code_raw,
                    expected_arr=eta,
                    expected_dep=etd,
                    delay_minutes=delay_min,
                    platform=pf,
                    distance_km=dist_km,
                    day=day_num,
                )
            )

    raw_name = str(lts.get("current_station_name") or "").replace("~", "").strip()
    station = raw_name.title() if raw_name.isupper() else (raw_name or None)
    status_code = str(lts.get("status") or "").strip().upper()
    if lts.get("at_src") or lts.get("at_dstn") or status_code == "A":
        state = "arrived"
    elif status_code == "S":
        state = "stopped"
    elif status_code in {"T", "D"}:
        state = "departed"
    else:
        state = "running"

    delay_minutes: int | None = None
    next_info = lts.get("next_stoppage_info")
    if isinstance(next_info, dict) and isinstance(next_info.get("next_stoppage_delay"), (int, float)):
        delay_minutes = max(0, int(next_info["next_stoppage_delay"]))
    elif isinstance(lts.get("delay"), (int, float)):
        delay_minutes = max(0, int(lts["delay"]))

    pf_raw = lts.get("platform_number")
    platform: str | None = None
    if pf_raw not in (None, "", 0, "0"):
        platform = f"PF {pf_raw}"

    ahead_km: float | None = None
    if isinstance(lts.get("ahead_distance"), (int, float)):
        ahead_km = float(lts["ahead_distance"])

    if not station and delay_minutes is None:
        return None, entries

    next_stop = next_info.get("next_stoppage") if isinstance(next_info, dict) else None
    raw_title = f"{state.title()} {station or ''}".strip()
    bits: list[str] = []
    if delay_minutes is not None:
        bits.append("On time" if delay_minutes == 0 else f"Late {delay_minutes} min")
    if next_stop:
        bits.append(f"Next: {str(next_stop).title()}")
    status = TrainStatus(
        state=state,
        station=station,
        station_key=_normalize_station_key(station),
        delay_minutes=delay_minutes,
        platform=platform,
        distance_km=ahead_km,
        raw_title=raw_title,
        raw_content=" | ".join(bits),
    )
    return status, entries


def parse_railyatri_html(html: str) -> TrainStatus | None:
    """Parse RailYatri __NEXT_DATA__ live status JSON."""
    status, _entries = parse_railyatri_bundle(html)
    return status


class RateLimitedLiveClient:
    """Rotates across multiple live train status providers with strict per-provider rate limits."""

    SUPPORTED_PROVIDERS = ("confirmtkt", "railyatri")

    def __init__(
        self,
        config: dict[str, Any],
        timetable: RouteTimetable | None = None,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
        rng: Callable[[float, float], float] = random.uniform,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.config = config
        self.timetable = timetable
        self.train_number = str(config.get("train_number") or "").strip()
        self.clock = clock
        self.rng = rng
        self.opener = opener

        configured = [
            str(p).strip().lower()
            for p in config.get("live_providers", list(self.SUPPORTED_PROVIDERS))
            if str(p).strip().lower() in self.SUPPORTED_PROVIDERS
        ]
        self.providers: list[str] = configured or list(self.SUPPORTED_PROVIDERS)

        raw_state_file = str(config.get("rate_state_file") or "live_rate_state.json")
        self.state_path = state_path or (
            Path(raw_state_file)
            if Path(raw_state_file).is_absolute()
            else Path(__file__).resolve().parent / raw_state_file
        )

        raw_tt_file = str(config.get("delayed_timetable_file") or "delayed_timetable.json")
        self.timetable_path = (
            Path(raw_tt_file)
            if Path(raw_tt_file).is_absolute()
            else Path(__file__).resolve().parent / raw_tt_file
        )
        self.last_timetable: list[TimetableEntry] = []

        self.enable_rate_limits = bool(config.get("enable_rate_limits", False))
        # Use user's configured interval without artificial 90s lock when rate limits are disabled
        self.min_interval_s = max(
            MIN_LIVE_POLL_FLOOR_SECONDS,
            float(config.get("live_poll_interval_seconds", 30)),
        )
        self.jitter_s = max(0.0, float(config.get("live_jitter_seconds", 3)))
        self.timeout_s = max(4.0, float(config.get("live_timeout_seconds", 15)))
        self.cache_s = max(0.0, float(config.get("live_cache_seconds", 0)))
        self.max_per_hour = max(0, int(config.get("max_live_requests_per_hour", 0)))
        self.max_per_day = max(0, int(config.get("max_live_requests_per_day", 0)))
        self.max_provider_per_hour = max(0, int(config.get("max_provider_requests_per_hour", 0)))
        self.max_provider_per_day = max(0, int(config.get("max_provider_requests_per_day", 0)))
        self.max_failures = max(1, int(config.get("max_consecutive_failures", 5)))
        self.max_backoff_s = max(self.min_interval_s, float(config.get("max_backoff_seconds", 300)))
        self.circuit_cooldown_s = max(60.0, float(config.get("circuit_breaker_cooldown_seconds", 300)))

        self.state = self._load_state()
        self._next_allowed_ts = 0.0

    def _default_provider_state(self) -> dict[str, Any]:
        return {
            "last_request_ts": 0.0,
            "hourly_ts": [],
            "daily_ts": [],
            "consecutive_failures": 0,
            "backoff_until_ts": 0.0,
            "circuit_open_until_ts": 0.0,
            "last_note": "",
        }

    def _default_state(self) -> dict[str, Any]:
        return {
            "last_request_ts": 0.0,
            "hourly_ts": [],
            "daily_ts": [],
            "consecutive_failures": 0,
            "backoff_until_ts": 0.0,
            "circuit_open_until_ts": 0.0,
            "last_response_ts": 0.0,
            "last_status": None,
            "last_note": "",
            "last_provider": "",
            "last_provider_idx": -1,
            "providers": {p: self._default_provider_state() for p in self.providers},
        }

    def _load_state(self) -> dict[str, Any]:
        state = self._default_state()
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        prov_map = state.get("providers")
        if not isinstance(prov_map, dict):
            prov_map = {}
        for p in self.providers:
            if not isinstance(prov_map.get(p), dict):
                prov_map[p] = self._default_provider_state()
        state["providers"] = prov_map
        return state

    def _save_state(self) -> None:
        try:
            self.state_path.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _prune_list(self, items: list[Any], now: float, window_s: float) -> list[float]:
        return [float(t) for t in items if now - float(t) < window_s]

    def _prune_windows(self, now: float) -> None:
        self.state["hourly_ts"] = self._prune_list(self.state.get("hourly_ts", []), now, 3600.0)
        self.state["daily_ts"] = self._prune_list(self.state.get("daily_ts", []), now, 86400.0)
        for p in self.providers:
            ps = self.state["providers"].setdefault(p, self._default_provider_state())
            ps["hourly_ts"] = self._prune_list(ps.get("hourly_ts", []), now, 3600.0)
            ps["daily_ts"] = self._prune_list(ps.get("daily_ts", []), now, 86400.0)

    def _status_from_cache(self) -> TrainStatus | None:
        raw = self.state.get("last_status")
        if not isinstance(raw, dict):
            return None
        return TrainStatus(
            state=str(raw.get("state", "running")),
            station=raw.get("station"),
            station_key=raw.get("station_key"),
            delay_minutes=raw.get("delay_minutes"),
            platform=raw.get("platform"),
            distance_km=raw.get("distance_km"),
            raw_title=str(raw.get("raw_title", "")),
            raw_content=str(raw.get("raw_content", "")),
        )

    def _store_status_cache(self, status: TrainStatus, now: float, provider: str) -> None:
        self.state["last_response_ts"] = now
        self.state["last_provider"] = provider
        self.state["last_status"] = {
            "state": status.state,
            "station": status.station,
            "station_key": status.station_key,
            "delay_minutes": status.delay_minutes,
            "platform": status.platform,
            "distance_km": status.distance_km,
            "raw_title": status.raw_title,
            "raw_content": status.raw_content,
        }

    def _provider_ready(self, provider: str, ts: float) -> tuple[bool, str]:
        ps = self.state["providers"].setdefault(provider, self._default_provider_state())
        if ts < float(ps.get("circuit_open_until_ts", 0.0)):
            wait_m = int((float(ps["circuit_open_until_ts"]) - ts) // 60) + 1
            return False, f"{provider}:circuit_open({wait_m}m)"
        if ts < float(ps.get("backoff_until_ts", 0.0)):
            wait_s = int(float(ps["backoff_until_ts"]) - ts)
            return False, f"{provider}:backoff({wait_s}s)"
        if self.enable_rate_limits and self.max_provider_per_hour > 0 and len(ps["hourly_ts"]) >= self.max_provider_per_hour:
            return False, f"{provider}:hourly_cap"
        if self.enable_rate_limits and self.max_provider_per_day > 0 and len(ps["daily_ts"]) >= self.max_provider_per_day:
            return False, f"{provider}:daily_cap"
        return True, "ok"

    def _select_provider(self, ts: float) -> tuple[str | None, int, str]:
        n = len(self.providers)
        start = (int(self.state.get("last_provider_idx", -1)) + 1) % n
        reasons: list[str] = []
        for offset in range(n):
            idx = (start + offset) % n
            prov = self.providers[idx]
            ok, reason = self._provider_ready(prov, ts)
            if ok:
                return prov, idx, "ok"
            reasons.append(reason)
        return None, -1, ",".join(reasons)

    def can_poll_now(self, now: float | None = None) -> tuple[bool, str]:
        ts = self.clock() if now is None else now
        self._prune_windows(ts)
        if self.cache_s > 0 and ts - float(self.state.get("last_response_ts", 0.0)) < self.cache_s and self.state.get("last_status"):
            return False, "cache_fresh"
        if ts < max(self._next_allowed_ts, float(self.state.get("last_request_ts", 0.0)) + self.min_interval_s):
            return False, "min_interval"
        if self.enable_rate_limits and self.max_per_hour > 0 and len(self.state["hourly_ts"]) >= self.max_per_hour:
            return False, f"hourly_budget_reached ({self.max_per_hour}/hr)"
        if self.enable_rate_limits and self.max_per_day > 0 and len(self.state["daily_ts"]) >= self.max_per_day:
            return False, f"daily_budget_reached ({self.max_per_day}/day)"
        prov, _idx, why = self._select_provider(ts)
        if prov is None:
            return False, f"all_providers_paused ({why})"
        return True, "ok"

    def _record_failure(
        self,
        provider: str,
        now: float,
        note: str,
        retry_after_s: float | None = None,
        trip_circuit: bool = False,
    ) -> None:
        ps = self.state["providers"].setdefault(provider, self._default_provider_state())
        fails = int(ps.get("consecutive_failures", 0)) + 1
        ps["consecutive_failures"] = fails
        ps["last_note"] = note
        jitter = self.rng(0.0, self.jitter_s) if self.jitter_s > 0 else 0.0
        if trip_circuit or fails >= self.max_failures:
            cooldown = max(self.circuit_cooldown_s, (retry_after_s or 0.0))
            ps["circuit_open_until_ts"] = now + cooldown + jitter
            ps["backoff_until_ts"] = ps["circuit_open_until_ts"]
        else:
            exp_backoff = min(self.max_backoff_s, self.min_interval_s * (2 ** (fails - 1)))
            delay = max(exp_backoff, retry_after_s or 0.0)
            ps["backoff_until_ts"] = now + delay + jitter
        self.state["consecutive_failures"] = fails
        self.state["last_note"] = f"{provider}:{note}"
        self._save_state()

    def build_url(
        self,
        provider: str = "confirmtkt",
        gps_fix: GPSFix | None = None,
        now_dt: datetime | None = None,
    ) -> str:
        if not self.train_number:
            raise ValueError("train_number is not set")
        if provider == "railyatri":
            start_day = self.timetable.estimate_start_day_offset(now_dt) if self.timetable else 0
            return f"https://www.railyatri.in/live-train-status/{urllib.parse.quote(self.train_number)}?start_day={start_day}"
        base = f"https://www.confirmtkt.com/train-running-status/{urllib.parse.quote(self.train_number)}"
        if not self.timetable or not self.timetable.stations:
            return base
        station_slug: str | None = None
        if gps_fix is not None:
            nearest = self.timetable.find_nearest(gps_fix.latitude, gps_fix.longitude)
            if nearest is not None:
                station_slug = nearest[0].confirmtkt_slug
                self.state["last_station_slug"] = station_slug
        if station_slug is None:
            remembered = str(self.state.get("last_station_slug") or "").strip()
            if remembered:
                station_slug = remembered
        if station_slug is None:
            est = self.timetable.estimate_current_station(now_dt) or self.timetable.stations[0]
            station_slug = est.confirmtkt_slug
        dt = now_dt or datetime.now()
        date_str = dt.strftime("%d-%b-%Y")
        params = urllib.parse.urlencode({"StationName": station_slug, "Date": date_str})
        return f"{base}?{params}"

    def _parse_bundle_for_provider(
        self,
        provider: str,
        html: str,
    ) -> tuple[TrainStatus | None, list[TimetableEntry]]:
        if provider == "railyatri":
            return parse_railyatri_bundle(html)
        return parse_confirmtkt_bundle(html)

    def _save_delayed_timetable(
        self,
        provider: str,
        entries: list[TimetableEntry],
        now: float,
    ) -> None:
        if not entries:
            return
        self.last_timetable = entries
        payload = {
            "train_number": self.train_number,
            "source": provider,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "stations": [
                {
                    "station": e.station,
                    "code": e.code,
                    "expected_arr": e.expected_arr,
                    "expected_dep": e.expected_dep,
                    "delay_minutes": e.delay_minutes,
                    "platform": e.platform,
                    "distance_km": e.distance_km,
                    "day": e.day,
                }
                for e in entries
            ],
        }
        try:
            self.timetable_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def fetch_status(
        self,
        gps_fix: GPSFix | None = None,
        force: bool = False,
    ) -> tuple[TrainStatus | None, str]:
        """Rotate across healthy providers with strict budgets, backoff, Retry-After, and circuit breaker."""
        if not self.train_number or not self.config.get("enable_live_status", True):
            return None, "disabled"

        now = self.clock()
        allowed, reason = self.can_poll_now(now)
        if not allowed and not (force and reason in {"min_interval", "cache_fresh"}):
            cached = self._status_from_cache() if reason in {"cache_fresh", "min_interval"} else None
            return cached, reason

        provider, idx, why = self._select_provider(now)
        if provider is None:
            return self._status_from_cache(), f"all_providers_paused ({why})"

        url = self.build_url(provider=provider, gps_fix=gps_fix)
        self._prune_windows(now)
        ps = self.state["providers"].setdefault(provider, self._default_provider_state())
        self.state["last_request_ts"] = now
        self.state["hourly_ts"].append(now)
        self.state["daily_ts"].append(now)
        self.state["last_provider_idx"] = idx
        ps["last_request_ts"] = now
        ps["hourly_ts"].append(now)
        ps["daily_ts"].append(now)
        jitter = self.rng(0.0, self.jitter_s) if self.jitter_s > 0 else 0.0
        self._next_allowed_ts = now + self.min_interval_s + jitter
        self._save_state()

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "AmazfitTrainMonitor/1.0 (personal Termux tool)",
                "Accept": "text/html",
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with self.opener(req, timeout=self.timeout_s) as resp:
                raw_bytes = resp.read()
                if (
                    str(resp.headers.get("Content-Encoding", "")).lower() == "gzip"
                    or raw_bytes[:2] == b"\x1f\x8b"
                ):
                    raw_bytes = gzip.decompress(raw_bytes)
                html = raw_bytes.decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            retry_after = parse_retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
            trip = exc.code in {403}
            note = f"http_{exc.code}"
            if retry_after is not None:
                note += f"_retry_after_{int(retry_after)}s"
            self._record_failure(provider, now, note, retry_after_s=retry_after, trip_circuit=trip)
            return None, f"{provider}:{note}"
        except Exception as exc:
            note = f"net_error_{type(exc).__name__}"
            self._record_failure(provider, now, note)
            return None, f"{provider}:{note}"

        low = html.lower()
        if any(marker in low for marker in ANTI_BOT_MARKERS):
            self._record_failure(provider, now, "anti_bot_detected", trip_circuit=True)
            return None, f"{provider}:anti_bot_circuit_open"

        parsed, entries = self._parse_bundle_for_provider(provider, html)
        if parsed is None:
            self._record_failure(provider, now, "parse_empty")
            return None, f"{provider}:parse_empty"

        self._save_delayed_timetable(provider, entries, now)
        ps["consecutive_failures"] = 0
        ps["backoff_until_ts"] = 0.0
        ps["circuit_open_until_ts"] = 0.0
        ps["last_note"] = "ok"
        self.state["consecutive_failures"] = 0
        self.state["backoff_until_ts"] = 0.0
        self.state["circuit_open_until_ts"] = 0.0
        self.state["last_note"] = f"{provider}:ok"
        self._store_status_cache(parsed, now, provider)
        self._save_state()
        return parsed, f"live_ok:{provider}"

    def budget_summary(self) -> str:
        self._prune_windows(self.clock())
        if not self.enable_rate_limits:
            return f"unlimited ({len(self.state['hourly_ts'])} in 1h, next_tt={len(self.last_timetable)})"
        per_prov = " ".join(
            f"{p}:{len(self.state['providers'][p]['hourly_ts'])}/{self.max_provider_per_hour or 'inf'}"
            for p in self.providers
        )
        return (
            f"total_hr={len(self.state['hourly_ts'])}/{self.max_per_hour or 'inf'} "
            f"day={len(self.state['daily_ts'])}/{self.max_per_day or 'inf'} [{per_prov}]"
        )


def load_config(path: Path) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"Config file must contain a JSON object: {path}")
        config.update(loaded)
    return config


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * earth_r * math.asin(min(1.0, math.sqrt(a)))


def parse_delay_minutes(text: str) -> int | None:
    if not text:
        return None
    if DELAY_EARLY_RE.search(text):
        return 0
    m_hr = DELAY_HR_MIN_RE.search(text)
    if m_hr:
        hours = int(m_hr.group("hours"))
        mins = int(m_hr.group("mins") or 0)
        return hours * 60 + mins
    m_min = DELAY_MIN_RE.search(text)
    if m_min:
        val = m_min.group("mins_a") or m_min.group("mins_b")
        if val is not None:
            return int(val)
    return None


def _clean_station_name(raw: str) -> str | None:
    # Stop at separators like middot/comma/pipe before trailing metadata
    first_chunk = STATION_SPLIT_RE.split(raw, maxsplit=1)[0]
    cleaned = TRAILING_STATION_NOISE_RE.sub("", first_chunk)
    cleaned = clean_whitespace(cleaned)
    # Reject fragments that are just numbers/times or generic words
    if not cleaned or len(cleaned) < 2:
        return None
    lower = cleaned.lower()
    if lower in {"time", "platform", "station", "destination", "delay", "schedule", "the", "a"}:
        return None
    if re.fullmatch(r"\d[\d\s:a-z]*", lower) and not re.search(r"[a-z]{2,}", lower):
        return None
    return cleaned


def _normalize_station_key(station: str | None) -> str | None:
    if not station:
        return None
    text = station.lower()
    # Strip trailing parenthesized code so "Katpadi Jn" and "Katpadi Jn (KPD)" match
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _is_non_live_text(combined_lower: str) -> bool:
    return any(phrase in combined_lower for phrase in NON_LIVE_PHRASES)


def _extract_station_and_state(parts: list[str]) -> tuple[str, str | None]:
    for part in parts:
        # Check arrived/departed/approaching patterns across middot-split clauses too
        for clause in STATION_SPLIT_RE.split(part):
            clause = clause.strip()
            if not clause:
                continue
            for state, pattern in STATION_PATTERNS:
                match = pattern.search(clause)
                if match:
                    station = _clean_station_name(match.group("station"))
                    if station:
                        # Distinguish "stopped at" from normal arrival? Treat both as arrived at station
                        # (extended stop duration tracker handles how long the train stays stopped).
                        return state, station
    # Keyword-only fallback when station name couldn't be parsed
    joined = " ".join(parts).lower()
    if re.search(r"\b(?:stopped|halted|waiting)\b", joined):
        return "stopped", None
    if re.search(r"\b(?:arrived|reached)\b", joined):
        return "arrived", None
    if re.search(r"\b(?:approaching|arriving)\b", joined):
        return "approaching", None
    if re.search(r"\b(?:departed|running|between|crossed)\b", joined):
        return "running", None
    return "running", None


def parse_train_notification(
    notif: dict[str, Any],
    allowed_packages: set[str],
) -> TrainStatus | None:
    pkg = str(notif.get("packageName", "")).strip()
    if pkg not in allowed_packages:
        return None

    title = str(notif.get("title") or "").strip()
    content = str(notif.get("content") or "").strip()
    sub_text = str(notif.get("subText") or "").strip()
    lines_raw = notif.get("lines")
    lines = (
        [str(line).strip() for line in lines_raw if str(line).strip()]
        if isinstance(lines_raw, list)
        else []
    )
    if not content and lines:
        content = " · ".join(lines)
    if not title and not content:
        return None

    parts = [p for p in (title, content, sub_text) if p]
    combined = " · ".join(parts)
    combined_lower = combined.lower()
    if _is_non_live_text(combined_lower):
        return None

    state, station = _extract_station_and_state(parts)
    delay_minutes = parse_delay_minutes(combined)

    pf_match = PLATFORM_RE.search(combined)
    platform = f"PF {pf_match.group(1).upper()}" if pf_match else None

    dist_match = DISTANCE_KM_RE.search(combined)
    distance_km = float(dist_match.group("val").replace(",", ".")) if dist_match else None

    has_live_signal = (
        station is not None
        or delay_minutes is not None
        or state in {"arrived", "stopped", "approaching"}
        or notif.get("ongoing") is True
    )
    if not has_live_signal:
        return None

    return TrainStatus(
        state=state,
        station=station,
        station_key=_normalize_station_key(station),
        delay_minutes=delay_minutes,
        platform=platform,
        distance_km=distance_km,
        raw_title=title,
        raw_content=content,
    )


def pick_best_train_status(
    notifications: list[dict[str, Any]],
    allowed_packages: set[str],
) -> TrainStatus | None:
    candidates: list[tuple[int, TrainStatus]] = []
    for notif in notifications:
        if not isinstance(notif, dict):
            continue
        parsed = parse_train_notification(notif, allowed_packages)
        if parsed is None:
            continue
        score = 0
        if notif.get("ongoing") is True:
            score += 4
        if parsed.state == "arrived":
            score += 4
        elif parsed.state == "stopped":
            score += 3
        elif parsed.state == "approaching":
            score += 2
        if parsed.station:
            score += 3
        if parsed.delay_minutes is not None:
            score += 1
        candidates.append((score, parsed))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def format_minutes(mins: int) -> str:
    if mins < 60:
        return f"{mins} min"
    h, m = divmod(mins, 60)
    return f"{h}h {m}m" if m else f"{h}h"


def _make_alert(config: dict[str, Any], title: str, content: str, reason: str) -> FormattedAlert:
    return FormattedAlert(
        title=truncate(clean_whitespace(title), int(config["max_title_length"])),
        content=truncate(content.strip(), int(config["max_content_length"])),
        reason=reason,
    )


class TrainAlertEngine:
    """Combines train app notifications with GPS stoppage detection."""

    def __init__(
        self,
        config: dict[str, Any],
        timetable: RouteTimetable | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.timetable = timetable
        self.clock = clock
        self.extended_stop_s = max(60.0, float(config["extended_stop_minutes"]) * 60.0)
        self.stop_repeat_s = max(0.0, float(config.get("stop_repeat_minutes", 0)) * 60.0)
        self.stop_radius_m = max(20.0, float(config["stop_radius_meters"]))
        self.network_stop_radius_m = max(
            self.stop_radius_m,
            float(config.get("network_stop_radius_meters", 450)),
        )
        self.station_radius_m = max(150.0, float(config.get("station_radius_meters", 600)))
        self.max_accuracy_m = float(config.get("max_gps_accuracy_meters", 300))
        self.delay_jump_min = max(1, int(config["delay_jump_minutes"]))
        self.delay_cooldown_s = max(0.0, float(config.get("delay_cooldown_seconds", 900)))
        self.periodic_checkup_s = max(0.0, float(config.get("periodic_checkup_minutes", 15)) * 60.0)
        self.last_watch_alert_time: float | None = None

        # Notification state
        self.last_station_name: str | None = None
        self.last_station_key: str | None = None
        self.last_state_name: str | None = None
        self.last_alerted_state_name: str | None = None
        self.seen_states: set[str] = set()
        self.alerted_station_keys: set[str] = set()
        self.last_alerted_arrived_key: str | None = None
        self.last_alerted_approach_key: str | None = None
        self.delayed_timetable: list[TimetableEntry] = []
        self.last_delay_min: int | None = None
        self.last_alerted_delay_min: int = 0
        self.last_delay_alert_time: float = -math.inf
        self.lower_delay_streak: int = 0
        self.zero_delay_streak: int = 0
        self.notif_stop_anchor_time: float | None = None
        self.notif_stop_alerted: bool = False
        self.notif_stop_last_alert_time: float = -math.inf

        # GPS stoppage state
        self.anchor_fix: GPSFix | None = None
        self.gps_stop_alerted: bool = False
        self.gps_stop_last_alert_time: float = -math.inf
        self.last_good_fix: GPSFix | None = None
        self.prev_good_fix: GPSFix | None = None
        self.last_speed_kmh: float | None = None
        self.last_speed_source: str = ""

    def _resolve_state(self, station_key: str | None = None) -> str | None:
        if self.timetable is not None and station_key:
            found = self.timetable.state_for_station_key(station_key)
            if found:
                return found
        return self.last_state_name

    def _update_state_and_maybe_alert(self, state_name: str | None, near_station: str | None) -> FormattedAlert | None:
        if not state_name:
            return None
        prev_alerted = self.last_alerted_state_name
        self.last_state_name = state_name
        # Each state only alerts once (prevents ping-pong if two providers lag across a border)
        if state_name in self.seen_states:
            return None
        self.seen_states.add(state_name)
        self.last_alerted_state_name = state_name
        if not self.config.get("alert_on_state_change", True):
            return None
        if prev_alerted is None:
            body = f"Near {near_station}" if near_station else "Current state"
            return _make_alert(self.config, f"STATE | {state_name}", body, "state_entered")
        body = f"{prev_alerted} -> {state_name}"
        if near_station:
            body = f"{body} | {near_station}"
        return _make_alert(self.config, f"STATE | {state_name}", body, "state_entered")

    def _context_line(self, status: TrainStatus | None = None) -> str:
        parts: list[str] = []
        station = status.station if (status and status.station) else self.last_station_name
        if station:
            parts.append(f"Near {station}")
        st_name = self._resolve_state(status.station_key if status else self.last_station_key)
        if st_name:
            parts.append(st_name)
        delay = status.delay_minutes if (status and status.delay_minutes is not None) else self.last_delay_min
        if delay is not None:
            parts.append("On time" if delay == 0 else f"Late {format_minutes(delay)}")
        return " | ".join(parts)

    def update_delayed_timetable(self, entries: list[TimetableEntry]) -> None:
        if entries:
            self.delayed_timetable = list(entries)

    def _next_stop_summary(self, current_station_key: str | None) -> str | None:
        if not self.delayed_timetable or not current_station_key:
            return None
        # Find current station index in delayed timetable and return next scheduled stop
        cur_idx = -1
        for i, entry in enumerate(self.delayed_timetable):
            if entry.station_key == current_station_key:
                cur_idx = i
                break
        if cur_idx < 0:
            # If current station is an intermediate passing point, find next scheduled route stop after it
            return None
        for entry in self.delayed_timetable[cur_idx + 1 :]:
            if self.timetable is None or self.timetable.find_station_by_key(entry.station_key) is not None:
                eta = entry.expected_arr or entry.expected_dep
                bits = [f"Next: {entry.station}"]
                if eta:
                    bits.append(eta)
                if entry.delay_minutes is not None:
                    bits.append("OT" if entry.delay_minutes == 0 else f"+{entry.delay_minutes}m")
                return " ".join(bits)
        return None

    def _station_detail_line(self, status: TrainStatus) -> str:
        parts: list[str] = []
        if status.state == "departed":
            parts.append("Departed")
        st_name = self._resolve_state(status.station_key)
        if st_name:
            parts.append(st_name)
        if status.platform:
            parts.append(status.platform)
        if status.delay_minutes is not None:
            parts.append("On time" if status.delay_minutes == 0 else f"Late {format_minutes(status.delay_minutes)}")
        if status.distance_km is not None:
            parts.append(f"{status.distance_km:g} km")
        next_line = self._next_stop_summary(status.station_key)
        body = " | ".join(parts) or (clean_whitespace(status.raw_content) if status.raw_content else "Train reached station")
        if next_line:
            return f"{body}\n{next_line}"
        return body

    def mark_alert_sent(self) -> None:
        self.last_watch_alert_time = self.clock()

    def update_live_speed(self, speed_kmh: float | None, source: str = "live") -> None:
        if speed_kmh is None:
            return
        clamped = max(0.0, min(160.0, float(speed_kmh)))
        self.last_speed_kmh = clamped
        self.last_speed_source = source

    def _compute_speed_from_fixes(self, prev: GPSFix, cur: GPSFix) -> float | None:
        if cur.speed_mps is not None and cur.speed_mps >= 0:
            kmh = cur.speed_mps * 3.6
            if kmh <= 160.0:
                return kmh
        dt = cur.timestamp - prev.timestamp
        if dt < 15.0:
            return None
        dist_m = haversine_meters(prev.latitude, prev.longitude, cur.latitude, cur.longitude)
        if dist_m < 80.0 and dt >= 45.0:
            return 0.0
        kmh = (dist_m / dt) * 3.6
        # Filter cell-tower jump spikes above Indian Express max speed
        if kmh > 160.0:
            return None
        return kmh

    def format_speed_text(self) -> str:
        if self.last_speed_kmh is None:
            return "-- km/h"
        rounded = int(round(self.last_speed_kmh))
        return f"{rounded} km/h"

    def build_persistent_status(self) -> tuple[str, str]:
        train_no = str(self.config.get("train_number") or "Train")
        speed_txt = self.format_speed_text()
        delay_txt = (
            "On time"
            if self.last_delay_min == 0
            else (f"Late {format_minutes(self.last_delay_min)}" if self.last_delay_min is not None else "Live")
        )
        title = f"{train_no} | {speed_txt} | {delay_txt}"
        loc_parts: list[str] = []
        if self.last_station_name:
            loc_parts.append(self.last_station_name)
        st_name = self._resolve_state(self.last_station_key)
        if st_name:
            loc_parts.append(st_name)
        lines = [title]
        if loc_parts:
            lines.append(" | ".join(loc_parts))
        next_line = self._next_stop_summary(self.last_station_key)
        if next_line:
            lines.append(next_line)
        return title, "\n".join(lines)

    def build_checkup_alert(self) -> FormattedAlert:
        station = self.last_station_name or f"Train {self.config.get('train_number', '')}".strip()
        title = f"STATUS | {station}"
        parts: list[str] = []
        st_name = self._resolve_state(self.last_station_key)
        if st_name:
            parts.append(st_name)
        if self.last_speed_kmh is not None:
            parts.append(self.format_speed_text())
        if self.last_delay_min is not None:
            parts.append("On time" if self.last_delay_min == 0 else f"Late {format_minutes(self.last_delay_min)}")
        if self.anchor_fix is not None and self.last_good_fix is not None:
            moved_m = haversine_meters(
                self.anchor_fix.latitude,
                self.anchor_fix.longitude,
                self.last_good_fix.latitude,
                self.last_good_fix.longitude,
            )
            radius_m = (
                self.network_stop_radius_m
                if self.last_good_fix.provider == "network"
                else self.stop_radius_m
            )
            if moved_m < radius_m:
                st_min = int(max(0.0, (self.last_good_fix.timestamp - self.anchor_fix.timestamp) // 60))
                if st_min >= 1:
                    parts.append(f"Stopped {format_minutes(st_min)}")
            else:
                parts.append("Moving")
        line1 = " | ".join(parts) or "Monitoring active"
        next_line = self._next_stop_summary(self.last_station_key)
        body = f"{line1}\n{next_line}" if next_line else line1
        return _make_alert(self.config, title, body, "periodic_checkup")

    def maybe_periodic_checkup(self) -> FormattedAlert | None:
        if self.periodic_checkup_s <= 0:
            return None
        now = self.clock()
        if self.last_watch_alert_time is None:
            self.last_watch_alert_time = now
            return None
        if (now - self.last_watch_alert_time) < self.periodic_checkup_s:
            return None
        self.last_watch_alert_time = now
        return self.build_checkup_alert()

    def process_status(self, status: TrainStatus | None) -> list[FormattedAlert]:
        alerts: list[FormattedAlert] = []
        now = self.clock()
        if status is None:
            return alerts

        if status.station:
            self.last_station_name = status.station
            self.last_station_key = status.station_key
            if self.timetable is not None:
                st_name = self.timetable.state_for_station_key(status.station_key)
                st_alert = self._update_state_and_maybe_alert(st_name, status.station)
                if st_alert is not None:
                    alerts.append(st_alert)

        # 1. Delay detection (debounced across rotating providers + cooldown)
        if status.delay_minutes is not None:
            self.last_delay_min = status.delay_minutes
            if status.delay_minutes == 0:
                self.lower_delay_streak = 0
                self.zero_delay_streak += 1
                if (
                    self.config.get("alert_on_back_on_time", True)
                    and self.last_alerted_delay_min >= self.delay_jump_min
                    and self.zero_delay_streak >= 2
                ):
                    where = f"At {self.last_station_name}" if self.last_station_name else "Train status"
                    alerts.append(
                        _make_alert(self.config, "ON TIME", where, "back_on_time")
                    )
                    self.last_alerted_delay_min = 0
                    self.last_delay_alert_time = now
            else:
                self.zero_delay_streak = 0
                delta = status.delay_minutes - self.last_alerted_delay_min
                if delta >= self.delay_jump_min:
                    self.lower_delay_streak = 0
                    cooldown_ok = (now - self.last_delay_alert_time) >= self.delay_cooldown_s
                    if cooldown_ok:
                        title = (
                            f"DELAY | {format_minutes(status.delay_minutes)} (+{delta}m)"
                            if self.last_alerted_delay_min > 0
                            else f"DELAY | {format_minutes(status.delay_minutes)}"
                        )
                        body = self._context_line(status) or "Train running late"
                        alerts.append(_make_alert(self.config, title, body, "delay_increased"))
                        self.last_alerted_delay_min = status.delay_minutes
                        self.last_delay_alert_time = now
                elif status.delay_minutes < self.last_alerted_delay_min - self.delay_jump_min:
                    # Only lower baseline after 3 consecutive lower readings so two providers
                    # reporting different delays (e.g. 35m vs 15m) can't ping-pong every minute.
                    self.lower_delay_streak += 1
                    if self.lower_delay_streak >= 3:
                        self.last_alerted_delay_min = max(0, status.delay_minutes)
                        self.lower_delay_streak = 0
                else:
                    self.lower_delay_streak = 0

        # 2. Station arrival / passed-scheduled-stop / approach alerts
        route_match = (
            self.timetable.find_station_by_key(status.station_key)
            if (self.timetable is not None and status.station_key)
            else None
        )
        should_ping_station = (
            status.state == "arrived"
            or (status.state in {"departed", "stopped"} and route_match is not None)
        )
        if should_ping_station:
            if (
                self.config.get("alert_on_every_station", True)
                and status.station_key
                and status.station_key not in self.alerted_station_keys
            ):
                self.alerted_station_keys.add(status.station_key)
                self.last_alerted_arrived_key = status.station_key
                display_station = (
                    f"{route_match.name} ({route_match.code})"
                    if route_match is not None and "(" not in (status.station or "")
                    else status.station
                )
                title = f"STATION | {display_station}"
                body = self._station_detail_line(status)
                alerts.append(_make_alert(self.config, title, body, "station_arrived"))
        elif status.state == "approaching":
            if (
                self.config.get("alert_on_approaching", False)
                and status.station_key
                and status.station_key != self.last_alerted_approach_key
                and status.station_key != self.last_alerted_arrived_key
            ):
                self.last_alerted_approach_key = status.station_key
                title = f"APPROACH | {status.station}"
                body = self._station_detail_line(status)
                alerts.append(_make_alert(self.config, title, body, "station_approaching"))
        elif status.state == "running":
            if status.station_key and status.station_key != self.last_alerted_arrived_key:
                self.last_alerted_arrived_key = None

        # 3. Notification-based extended stoppage fallback (works even if GPS has no lock)
        if status.state in {"arrived", "stopped"}:
            if self.notif_stop_anchor_time is None:
                self.notif_stop_anchor_time = now
                self.notif_stop_alerted = False
            elif not self.gps_stop_alerted:
                stopped_s = now - self.notif_stop_anchor_time
                if stopped_s >= self.extended_stop_s:
                    should_fire = not self.notif_stop_alerted or (
                        self.stop_repeat_s > 0
                        and (now - self.notif_stop_last_alert_time) >= self.stop_repeat_s
                    )
                    if should_fire:
                        stopped_min = int(stopped_s // 60)
                        self.notif_stop_alerted = True
                        self.notif_stop_last_alert_time = now
                        title = f"STOPPED | {format_minutes(stopped_min)}"
                        body = self._context_line(status) or "Extended halt at station"
                        alerts.append(_make_alert(self.config, title, body, "extended_stop_notif"))
        else:
            self.notif_stop_anchor_time = None
            self.notif_stop_alerted = False
            self.notif_stop_last_alert_time = -math.inf

        return alerts

    def process_gps(self, fix: GPSFix | None) -> list[FormattedAlert]:
        alerts: list[FormattedAlert] = []
        if fix is None:
            return alerts
        if fix.accuracy is not None and fix.accuracy > self.max_accuracy_m:
            return alerts

        self.prev_good_fix = self.last_good_fix
        self.last_good_fix = fix
        if fix.speed_mps is not None and fix.speed_mps > 0:
            self.update_live_speed(fix.speed_mps * 3.6, source=fix.provider)
        elif self.prev_good_fix is not None:
            est_kmh = self._compute_speed_from_fixes(self.prev_good_fix, fix)
            if est_kmh is not None:
                self.update_live_speed(est_kmh, source=fix.provider)

        # 1. Offline route-station proximity & state detection (works 100% offline with cached timetable)
        if self.timetable is not None:
            nearest = self.timetable.find_nearest(fix.latitude, fix.longitude)
            if nearest is not None:
                near_station, dist_m = nearest
                if near_station.state:
                    st_alert = self._update_state_and_maybe_alert(
                        near_station.state,
                        f"{near_station.name} ({near_station.code})",
                    )
                    if st_alert is not None:
                        alerts.append(st_alert)
                if dist_m <= self.station_radius_m:
                    station = near_station
                    est_delay = self.last_delay_min
                    if est_delay is None:
                        est_delay = self.timetable.estimate_delay_minutes(station)
                    status = TrainStatus(
                        state="arrived",
                        station=f"{station.name} ({station.code})",
                        station_key=station.station_key,
                        delay_minutes=est_delay,
                        platform=f"PF {station.platform}" if station.platform else None,
                        distance_km=None,
                        raw_title=f"GPS near {station.name}",
                        raw_content="",
                    )
                    alerts.extend(self.process_status(status))

        if self.anchor_fix is None:
            self.anchor_fix = fix
            return alerts

        moved_m = haversine_meters(
            self.anchor_fix.latitude,
            self.anchor_fix.longitude,
            fix.latitude,
            fix.longitude,
        )
        radius_m = self.network_stop_radius_m if fix.provider == "network" else self.stop_radius_m
        if moved_m >= radius_m:
            was_stopped = self.gps_stop_alerted
            self.anchor_fix = fix
            self.gps_stop_alerted = False
            self.gps_stop_last_alert_time = -math.inf
            if was_stopped and self.config.get("alert_on_resume", True):
                body = self._context_line() or "Train started moving again"
                alerts.append(_make_alert(self.config, "MOVING | Resumed", body, "train_resumed"))
            return alerts

        stopped_s = fix.timestamp - self.anchor_fix.timestamp
        if stopped_s < self.extended_stop_s:
            return alerts

        should_fire = not self.gps_stop_alerted or (
            self.stop_repeat_s > 0
            and (fix.timestamp - self.gps_stop_last_alert_time) >= self.stop_repeat_s
        )
        if should_fire:
            # Avoid firing a duplicate stop alert in the same cycle if notif fallback just alerted
            now_mono = self.clock()
            if self.notif_stop_alerted and (
                self.stop_repeat_s == 0
                or (now_mono - self.notif_stop_last_alert_time) < self.stop_repeat_s
            ):
                self.gps_stop_alerted = True
                self.gps_stop_last_alert_time = fix.timestamp
                return alerts
            stopped_min = int(stopped_s // 60)
            self.gps_stop_alerted = True
            self.gps_stop_last_alert_time = fix.timestamp
            # Suppress duplicate notification-based stop alert for the same stop
            self.notif_stop_alerted = True
            self.notif_stop_last_alert_time = now_mono
            title = f"STOPPED | {format_minutes(stopped_min)}"
            body = self._context_line() or f"Train halted ({fix.provider} fix)"
            alerts.append(_make_alert(self.config, title, body, "extended_stop_gps"))
        return alerts


class LocationPermissionError(RuntimeError):
    """Raised when Termux:API lacks Android location permission."""


def fetch_gps_fix(config: dict[str, Any], clock: Callable[[], float] = time.monotonic) -> GPSFix | None:
    providers = list(config.get("gps_providers", ["gps", "network"]))
    timeout = float(config.get("gps_timeout_seconds", 12))
    saw_permission_error = False

    for provider in providers:
        try:
            proc = subprocess.run(
                ["termux-location", "-p", str(provider), "-r", "once"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise LocationPermissionError("termux-location command not found.") from exc
        except subprocess.TimeoutExpired:
            continue

        raw = proc.stdout.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("error"):
            err_msg = str(data["error"])
            if "permission" in err_msg.lower():
                saw_permission_error = True
                break
            continue
        if isinstance(data, dict) and "latitude" in data and "longitude" in data:
            acc = data.get("accuracy")
            spd = data.get("speed")
            return GPSFix(
                latitude=float(data["latitude"]),
                longitude=float(data["longitude"]),
                accuracy=float(acc) if acc is not None else None,
                provider=str(data.get("provider") or provider),
                timestamp=clock(),
                speed_mps=float(spd) if isinstance(spd, (int, float)) and spd >= 0 else None,
            )

    if saw_permission_error:
        raise LocationPermissionError(
            "Location permission missing for Termux:API. "
            "Enable Android Settings -> Apps -> Termux:API -> Permissions -> Location -> Allow all the time."
        )
    return None


def print_alert(alert: FormattedAlert) -> None:
    body_one_line = alert.content.replace("\n", " | ")
    print(f"[{time.strftime('%H:%M:%S')}] {alert.reason}: {alert.title} -- {body_one_line}")


def run_test_alert(client: TermuxClient, config: dict[str, Any]) -> int:
    alert = _make_alert(config, "STATION | Katpadi Jn", "PF 2 | Late 10 min", "test")
    print(f"Sending test train alert:\n  Title:   {alert.title}\n  Content: {alert.content}")
    try:
        client.post_notification(alert)
    except TermuxAPIError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print("Sent! Check your Amazfit GTS 2 mini.")
    return 0


def run_check_gps(config: dict[str, Any]) -> int:
    print("Testing termux-location (this may take up to ~15s)...")
    try:
        fix = fetch_gps_fix(config)
    except LocationPermissionError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    if fix is None:
        print("No GPS/network fix returned right now (try near a window or enable Location toggle).")
        return 1
    print(
        f"OK: provider={fix.provider} lat={fix.latitude:.5f} lon={fix.longitude:.5f} "
        f"accuracy={fix.accuracy:.0f}m" if fix.accuracy is not None else
        f"OK: provider={fix.provider} lat={fix.latitude:.5f} lon={fix.longitude:.5f}"
    )
    return 0


def run_dump(client: TermuxClient, allowed_packages: set[str], show_all: bool) -> int:
    try:
        notifications = client.list_notifications()
    except TermuxAPIError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    filtered = (
        notifications
        if show_all
        else [n for n in notifications if str(n.get("packageName", "")).strip() in allowed_packages]
    )
    print(json.dumps(filtered, indent=2, ensure_ascii=False))
    return 0


def run_simulation(config: dict[str, Any]) -> int:
    allowed = set(config["packages"])
    now = [0.0]
    engine = TrainAlertEngine(config, clock=lambda: now[0])
    pkg = next(iter(allowed))

    print(
        f"Simulating train trip (stop>{config['extended_stop_minutes']}m, "
        f"delay_jump>={config['delay_jump_minutes']}m):\n"
    )
    events: list[tuple[float, str, dict[str, Any] | None, GPSFix | None]] = [
        (0, "Departing origin", {"packageName": pkg, "ongoing": True, "title": "12621 Express", "content": "Departed Chennai Central · On time"}, GPSFix(13.0827, 80.2707, 20, "gps", 0)),
        (60, "Moving fast", {"packageName": pkg, "ongoing": True, "title": "12621 Express", "content": "Next: Arakkonam Jn · 40 km · On time"}, GPSFix(13.0827, 80.2100, 20, "gps", 60)),
        (120, "Small 2m delay (skip)", {"packageName": pkg, "ongoing": True, "title": "12621 Express", "content": "Next: Arakkonam Jn · 25 km · 2 min late"}, GPSFix(13.0827, 80.1500, 20, "gps", 120)),
        (180, "Delay hits 6m", {"packageName": pkg, "ongoing": True, "title": "12621 Express", "content": "Next: Arakkonam Jn · 15 km · 6 min late"}, GPSFix(13.0827, 80.0800, 20, "gps", 180)),
        (240, "Arrives Arakkonam", {"packageName": pkg, "ongoing": True, "title": "At Arakkonam Jn (AJJ)", "content": "PF 3 · Late by 6 min"}, GPSFix(13.0840, 79.6700, 20, "gps", 240)),
        (360, "Still halted 2m (ok)", {"packageName": pkg, "ongoing": True, "title": "At Arakkonam Jn (AJJ)", "content": "PF 3 · Late by 6 min"}, GPSFix(13.0841, 79.6701, 20, "gps", 360)),
        (560, "Still halted >5m!", {"packageName": pkg, "ongoing": True, "title": "At Arakkonam Jn (AJJ)", "content": "PF 3 · Late by 12 min"}, GPSFix(13.0841, 79.6701, 20, "gps", 560)),
        (660, "Resumes moving", {"packageName": pkg, "ongoing": True, "title": "12621 Express", "content": "Departed Arakkonam Jn · Late by 12 min"}, GPSFix(13.0841, 79.6600, 20, "gps", 660)),
        (780, "Unscheduled outer stop anchor", None, GPSFix(13.0500, 79.5000, 20, "gps", 780)),
        (1100, "Unscheduled outer stop 5m+", None, GPSFix(13.0501, 79.5001, 20, "gps", 1100)),
        (1200, "Arrives Katpadi", {"packageName": pkg, "ongoing": True, "title": "Reached Katpadi Jn (KPD)", "content": "PF 2 · Late by 12 min"}, GPSFix(12.9716, 79.1382, 20, "gps", 1200)),
    ]

    for t, label, notif, fix in events:
        now[0] = t
        alerts: list[FormattedAlert] = []
        if notif is not None:
            status = parse_train_notification(notif, allowed)
            alerts.extend(engine.process_status(status))
        if fix is not None:
            alerts.extend(engine.process_gps(fix))
        if not alerts:
            print(f"[t={t:4.0f}s] skip   ({label})")
        for a in alerts:
            body_one_line = a.content.replace("\n", " | ")
            print(f"[t={t:4.0f}s] ALERT  ({a.reason}): {a.title}  --  {body_one_line}")
    return 0


def _format_minutes_hhmm(raw_mins: Any) -> str | None:
    if not isinstance(raw_mins, (int, float)) or raw_mins <= 0:
        return None
    total = int(raw_mins) % 1440
    h, m = divmod(total, 60)
    return f"{h:02d}:{m:02d}"


def _parse_run_days_csv(raw: Any) -> list[str]:
    if not raw:
        return []
    days: list[str] = []
    valid = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
    for part in re.split(r"[,;\s/]+", str(raw)):
        key = part.strip()[:3].title()
        if key in valid and key not in days:
            days.append(key)
    return days


def _title_case_name(raw: Any) -> str:
    text = clean_whitespace(str(raw or "").replace("~", ""))
    return text.title() if text.isupper() else text


def parse_railyatri_timetable(html: str, train_number: str) -> dict[str, Any] | None:
    """Build a cached route dict (stops, coords, states, schedule, run_days) from RailYatri HTML."""
    if not html:
        return None
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return None
    try:
        payload = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    pp = payload.get("props", {}).get("pageProps") or {}
    tt_list = pp.get("timeTableData")
    lts = pp.get("ltsData") if isinstance(pp.get("ltsData"), dict) else {}
    if not isinstance(tt_list, list) or not tt_list or not isinstance(tt_list[0], dict):
        return None

    tt0 = tt_list[0]
    raw_route = tt0.get("route")
    if not isinstance(raw_route, list) or not raw_route:
        return None

    stations: list[dict[str, Any]] = []
    total_rows = len(raw_route)
    for idx, item in enumerate(raw_route):
        if not isinstance(item, dict):
            continue
        is_endpoint = idx == 0 or idx == total_rows - 1
        if not is_endpoint and item.get("stop") is not True:
            continue
        code = str(item.get("station_code") or "").strip().upper()
        name = _title_case_name(item.get("station_name"))
        if not code or not name:
            continue
        state_raw = _title_case_name(item.get("state_name")) or None
        pf_raw = item.get("platform_number")
        pf = str(int(pf_raw)) if isinstance(pf_raw, (int, float)) and int(pf_raw) > 0 else (
            str(pf_raw).strip() if isinstance(pf_raw, str) and pf_raw.strip() not in {"", "0"} else None
        )
        try:
            lat = round(float(item["lat"]), 6) if item.get("lat") not in (None, "", 0, "0") else None
            lon = round(float(item["lng"]), 6) if item.get("lng") not in (None, "", 0, "0") else None
        except (TypeError, ValueError):
            lat, lon = None, None
        try:
            dist_km = int(round(float(item.get("distance_from_source") or 0)))
        except (TypeError, ValueError):
            dist_km = 0
        arr_day = int(item.get("day") or item.get("d_day") or 1)
        dep_day = int(item.get("d_day") or arr_day)
        sch_arr = None if idx == 0 else _format_minutes_hhmm(item.get("sta_min"))
        sch_dep = None if idx == total_rows - 1 else _format_minutes_hhmm(item.get("std_min"))
        stations.append(
            {
                "seq": len(stations) + 1,
                "code": code,
                "name": name,
                "distance_km": dist_km,
                "platform": pf,
                "sch_arr": sch_arr,
                "sch_arr_day": arr_day,
                "sch_dep": sch_dep,
                "sch_dep_day": dep_day,
                "lat": lat,
                "lon": lon,
                "state": state_raw,
            }
        )

    if not stations:
        return None

    train_name = _title_case_name(tt0.get("train_name") or lts.get("train_name") or f"Train {train_number}")
    run_days = _parse_run_days_csv(tt0.get("run_days") or lts.get("run_days"))
    return {
        "train_number": str(tt0.get("train_number") or train_number).strip(),
        "train_name": train_name,
        "source": stations[0]["code"],
        "destination": stations[-1]["code"],
        "run_days": run_days,
        "stations": stations,
    }


def fetch_and_cache_route(
    train_number: str,
    out_path: Path | None = None,
    timeout: float = 20.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> RouteTimetable | None:
    """Fetch any Indian Railways train route once from RailYatri and cache it as JSON."""
    clean_no = re.sub(r"\D+", "", str(train_number))
    if not clean_no:
        return None
    target = out_path or (ROUTES_DIR / f"{clean_no}.json")
    url = f"https://www.railyatri.in/live-train-status/{urllib.parse.quote(clean_no)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "AmazfitTrainMonitor/1.0 (personal Termux tool)",
            "Accept": "text/html",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with opener(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
            if (
                str(resp.headers.get("Content-Encoding", "")).lower() == "gzip"
                or raw_bytes[:2] == b"\x1f\x8b"
            ):
                raw_bytes = gzip.decompress(raw_bytes)
            html = raw_bytes.decode("utf-8", "ignore")
    except Exception as exc:
        print(f"[WARN] Could not auto-fetch route {clean_no}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None

    if any(marker in html.lower() for marker in ANTI_BOT_MARKERS):
        print(f"[WARN] Anti-bot challenge while fetching route {clean_no}; skipping auto-cache.", file=sys.stderr)
        return None

    route_data = parse_railyatri_timetable(html, clean_no)
    if route_data is None:
        print(f"[WARN] No timetable data found for train {clean_no}.", file=sys.stderr)
        return None

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(route_data, indent=2, ensure_ascii=False), encoding="utf-8")
    states = len({s["state"] for s in route_data["stations"] if s.get("state")})
    print(
        f"Cached route {route_data['train_number']} ({route_data['train_name']}): "
        f"{len(route_data['stations'])} stops across {states} states -> {target}"
    )
    return RouteTimetable.from_file(target)


def load_timetable_for_config(config: dict[str, Any], auto_fetch: bool = True) -> RouteTimetable | None:
    raw_path = str(config.get("route_file") or "").strip()
    if raw_path:
        path = (
            Path(raw_path)
            if Path(raw_path).is_absolute()
            else Path(__file__).resolve().parent / raw_path
        )
        tt = RouteTimetable.from_file(path)
        if tt is not None:
            return tt
    train_no = str(config.get("train_number") or "").strip()
    if not train_no:
        return None
    default_path = ROUTES_DIR / f"{train_no}.json"
    tt = RouteTimetable.from_file(default_path)
    if tt is not None:
        return tt
    if auto_fetch and config.get("enable_live_status", True):
        return fetch_and_cache_route(train_no, out_path=default_path)
    return None


def run_check_live(config: dict[str, Any], timetable: RouteTimetable | None) -> int:
    live_client = RateLimitedLiveClient(config, timetable=timetable)
    gps_fix: GPSFix | None = None
    try:
        gps_fix = fetch_gps_fix(config)
    except LocationPermissionError:
        pass
    status, note = live_client.fetch_status(gps_fix=gps_fix)
    print(f"Live status check: note={note} budget=[{live_client.budget_summary()}]")
    if status is None:
        print("No live status returned right now (rate-limit/network fallback active).")
        return 1
    prefix = "OK" if note.startswith("live_ok") else f"OK (cached: {note})"
    print(
        f"{prefix}: state={status.state} station={status.station} delay={status.delay_minutes}m "
        f"raw='{status.raw_title} | {status.raw_content}'"
    )
    return 0


def run_show_timetable(config: dict[str, Any], timetable: RouteTimetable | None) -> int:
    live_client = RateLimitedLiveClient(config, timetable=timetable)
    gps_fix: GPSFix | None = None
    try:
        gps_fix = fetch_gps_fix(config)
    except LocationPermissionError:
        pass
    status, note = live_client.fetch_status(gps_fix=gps_fix, force=True)
    if status is not None:
        print(f"Live [{note}]: {status.raw_title} | {status.raw_content}")
    else:
        print(f"Live check returned: {note}")
    entries = live_client.last_timetable
    if not entries:
        print("No delayed timetable rows returned right now.")
        return 1
    print(f"\nDelayed timetable ({len(entries)} stops, saved to {live_client.timetable_path.name}):")
    print(f"{'Station':26s} {'Code':5s} {'Arr':6s} {'Dep':6s} {'Delay':8s} {'PF':5s}")
    print("-" * 62)
    for e in entries:
        # Show all scheduled route stops when timetable is available (else all rows)
        if timetable is not None and timetable.find_station_by_key(e.station_key) is None:
            continue
        code = e.code or "-"
        arr = e.expected_arr or "--:--"
        dep = e.expected_dep or "--:--"
        d_str = "OT" if e.delay_minutes == 0 else (f"+{e.delay_minutes}m" if e.delay_minutes is not None else "-")
        pf = e.platform or "-"
        print(f"{truncate(e.station, 25):26s} {code:5s} {arr:6s} {dep:6s} {d_str:8s} {pf:5s}")
    return 0


def run_ping(client: TermuxClient, config: dict[str, Any], timetable: RouteTimetable | None) -> int:
    live_client = RateLimitedLiveClient(config, timetable=timetable)
    engine = TrainAlertEngine(config, timetable=timetable)
    gps_fix: GPSFix | None = None
    try:
        gps_fix = fetch_gps_fix(config)
    except LocationPermissionError:
        pass
    live_status, note = live_client.fetch_status(gps_fix=gps_fix, force=True)
    if live_client.last_timetable:
        engine.update_delayed_timetable(live_client.last_timetable)
    if gps_fix is not None:
        engine.process_gps(gps_fix)
    if live_status is not None:
        engine.process_status(live_status)
    alert = engine.build_checkup_alert()
    print(f"Ping [{note}]:\n  Title:   {alert.title}\n  Content: {alert.content}")
    try:
        client.post_notification(alert)
    except TermuxAPIError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print("Sent! Check your Amazfit GTS 2 mini.")
    return 0


def post_persistent_notification(config: dict[str, Any], title: str, content: str) -> None:
    notif_id = str(config.get("persistent_notification_id") or "amazfit_train_live")
    timeout = float(config.get("command_timeout_seconds", 12))
    cmd = [
        "termux-notification",
        "--id",
        notif_id,
        "--title",
        title,
        "--content",
        content,
        "--ongoing",
        "--alert-once",
        "--priority",
        "low",
    ]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def remove_persistent_notification(config: dict[str, Any]) -> None:
    notif_id = str(config.get("persistent_notification_id") or "amazfit_train_live")
    try:
        subprocess.run(["termux-notification-remove", notif_id], capture_output=True, text=True, timeout=5, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


class DoubleTapVolumeTrigger:
    """Detects two quick music volume increases (e.g. from watch Music Vol+ button)."""

    def __init__(
        self,
        window_seconds: float = 6.0,
        cooldown_seconds: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_s = max(1.0, float(window_seconds))
        self.cooldown_s = max(0.0, float(cooldown_seconds))
        self.clock = clock
        self.prev_vol: int | None = None
        self.inc_times: list[float] = []
        self.base_vol: int | None = None
        self.last_trigger_ts: float = -math.inf

    def update(self, cur_vol: int | None) -> int | None:
        """Return base_vol to restore when double Vol+ fires, else None."""
        if cur_vol is None:
            return None
        now = self.clock()
        if self.prev_vol is None:
            self.prev_vol = cur_vol
            return None

        delta = cur_vol - self.prev_vol
        prev = self.prev_vol
        self.prev_vol = cur_vol

        # Prune old taps outside window
        self.inc_times = [t for t in self.inc_times if (now - t) <= self.window_s]
        if not self.inc_times:
            self.base_vol = None

        if delta <= 0:
            return None

        if (now - self.last_trigger_ts) < self.cooldown_s:
            return None

        if self.base_vol is None:
            self.base_vol = prev

        # Fast double-tap between polls can jump by >= 2 in one step
        taps_to_add = min(2, delta)
        for _ in range(taps_to_add):
            self.inc_times.append(now)

        if len(self.inc_times) >= 2:
            restore_to = self.base_vol
            self.inc_times.clear()
            self.base_vol = None
            self.last_trigger_ts = now
            return restore_to
        return None

    def note_restored(self, vol: int) -> None:
        self.prev_vol = vol
        self.inc_times.clear()
        self.base_vol = None


def get_music_volume(timeout: float = 5.0) -> int | None:
    try:
        proc = subprocess.run(
            ["termux-volume"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        streams = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(streams, list):
        return None
    for item in streams:
        if isinstance(item, dict) and item.get("stream") == "music":
            vol = item.get("volume")
            if isinstance(vol, (int, float)):
                return int(vol)
    return None


def set_music_volume(vol: int, timeout: float = 5.0) -> bool:
    try:
        proc = subprocess.run(
            ["termux-volume", "music", str(max(0, int(vol)))],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def run_monitor(client: TermuxClient, config: dict[str, Any], dry_run: bool, verbose: bool) -> int:
    allowed = set(config["packages"])
    poll_interval = max(2.0, float(config["poll_interval_seconds"]))
    gps_interval = max(10.0, float(config["gps_interval_seconds"]))
    timetable = load_timetable_for_config(config)
    live_client = RateLimitedLiveClient(config, timetable=timetable)
    engine = TrainAlertEngine(config, timetable=timetable)
    stop = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    use_wake_lock = bool(config.get("use_wake_lock")) and not dry_run
    if use_wake_lock:
        client.wake_lock()

    tt_info = (
        f"{timetable.train_number} ({len(timetable.stations)} stops)"
        if timetable is not None
        else "none"
    )
    use_vol_trigger = bool(config.get("enable_volume_trigger", True))
    vol_interval = max(1.0, float(config.get("volume_poll_interval_seconds", 2.0)))
    vol_trigger = DoubleTapVolumeTrigger(
        window_seconds=float(config.get("volume_trigger_window_seconds", 6.0)),
        cooldown_seconds=float(config.get("volume_trigger_cooldown_seconds", 15.0)),
    )
    print(
        f"Train Monitor running: route={tt_info}, live={config.get('enable_live_status', True)} "
        f"(poll={int(live_client.min_interval_s)}s), gps={gps_interval}s, "
        f"stop>{config['extended_stop_minutes']}m, delay_jump>={config['delay_jump_minutes']}m, "
        f"checkup={config.get('periodic_checkup_minutes', 15)}m, "
        f"vol_trigger={use_vol_trigger}, dry_run={dry_run}. Ctrl+C to stop."
    )
    last_main_poll = -math.inf
    last_gps_poll = -math.inf
    last_vol_poll = -math.inf
    gps_warned = False
    notif_backoff_until = -math.inf
    notif_warned = False
    last_live_note = ""
    last_persistent_payload: tuple[str, str] | None = None
    loop_sleep = min(poll_interval, vol_interval) if use_vol_trigger else poll_interval
    try:
        while not stop:
            now = time.monotonic()
            alerts: list[FormattedAlert] = []

            # 0. Watch Music double Vol+ trigger (fast lightweight check)
            if use_vol_trigger and (now - last_vol_poll) >= vol_interval:
                last_vol_poll = now
                cur_vol = get_music_volume()
                restore_vol = vol_trigger.update(cur_vol)
                if restore_vol is not None:
                    print(f"[{time.strftime('%H:%M:%S')}] watch_trigger: double Vol+ -> sending status ping")
                    if config.get("restore_volume_after_trigger", True) and not dry_run:
                        if set_music_volume(restore_vol):
                            vol_trigger.note_restored(restore_vol)
                    if config.get("enable_live_status", True) and config.get("train_number"):
                        live_status, note = live_client.fetch_status(gps_fix=engine.last_good_fix, force=True)
                        if live_status is not None and note.startswith("live_ok"):
                            engine.update_delayed_timetable(live_client.last_timetable)
                            engine.process_status(live_status)
                    ping_alert = engine.build_checkup_alert()
                    alerts.append(ping_alert)

            run_main_cycle = (now - last_main_poll) >= poll_interval
            if run_main_cycle:
                last_main_poll = now

                # 1. Notification polling (optional; off by default to avoid Termux:API ResultReturner collisions)
                if config.get("enable_notifications", False) and now >= notif_backoff_until:
                    try:
                        notifications = client.list_notifications()
                        if notif_warned:
                            print(f"[{time.strftime('%H:%M:%S')}] notif: recovered.")
                            notif_warned = False
                        status = pick_best_train_status(notifications, allowed)
                        if verbose and status:
                            print(
                                f"[{time.strftime('%H:%M:%S')}] notif state={status.state} "
                                f"station={status.station} delay={status.delay_minutes}"
                            )
                        alerts.extend(engine.process_status(status))
                    except TermuxAPIError as exc:
                        notif_backoff_until = now + 60.0
                        if not notif_warned:
                            print(
                                f"[WARN] {exc} (retrying notifications every 60s; GPS + live status continue)",
                                file=sys.stderr,
                            )
                            notif_warned = True

                # 2. GPS polling (offline station proximity + extended stoppage + resume)
                if (now - last_gps_poll) >= gps_interval:
                    last_gps_poll = now
                    try:
                        fix = fetch_gps_fix(config)
                        gps_warned = False
                        if verbose and fix:
                            near = (
                                timetable.find_nearest(fix.latitude, fix.longitude)
                                if timetable is not None
                                else None
                            )
                            near_str = (
                                f" nearest={near[0].code}({near[1]/1000:.1f}km,{near[0].state or '?'})"
                                if near
                                else ""
                            )
                            stop_str = ""
                            if engine.anchor_fix is not None:
                                mv = haversine_meters(
                                    engine.anchor_fix.latitude,
                                    engine.anchor_fix.longitude,
                                    fix.latitude,
                                    fix.longitude,
                                )
                                st_min = max(0.0, (fix.timestamp - engine.anchor_fix.timestamp) / 60.0)
                                stop_str = f" moved={mv:.0f}m stationary={st_min:.1f}m"
                            print(
                                f"[{time.strftime('%H:%M:%S')}] gps {fix.provider} "
                                f"({fix.latitude:.5f}, {fix.longitude:.5f}) acc={fix.accuracy}{near_str}{stop_str}"
                            )
                        alerts.extend(engine.process_gps(fix))
                    except LocationPermissionError as exc:
                        if not gps_warned:
                            print(f"[WARN] {exc} (continuing without GPS)", file=sys.stderr)
                            gps_warned = True

                # 3. Rotating live status polling
                if config.get("enable_live_status", True) and config.get("train_number"):
                    live_status, note = live_client.fetch_status(gps_fix=engine.last_good_fix)
                    if note != last_live_note and not note.startswith("live_ok") and note not in {"min_interval", "cache_fresh", "disabled"}:
                        print(
                            f"[{time.strftime('%H:%M:%S')}] live: {note} "
                            f"[{live_client.budget_summary()}]"
                        )
                        last_live_note = note
                    if live_status is not None and note.startswith("live_ok"):
                        engine.update_delayed_timetable(live_client.last_timetable)
                        print(
                            f"[{time.strftime('%H:%M:%S')}] [{note}] state={live_status.state} "
                            f"station={live_status.station} delay={live_status.delay_minutes}m "
                            f"[{live_client.budget_summary()}]"
                        )
                        alerts.extend(engine.process_status(live_status))

            if alerts:
                engine.mark_alert_sent()
            elif run_main_cycle:
                checkup = engine.maybe_periodic_checkup()
                if checkup is not None:
                    alerts.append(checkup)

            for alert in alerts:
                print_alert(alert)
                if not dry_run:
                    try:
                        client.post_notification(alert)
                        time.sleep(0.4)
                    except TermuxAPIError as exc:
                        print(f"[WARN] {exc}", file=sys.stderr)

            # Silent persistent notification with live speed, station, delay & next stop (opt-in via --persistent)
            if run_main_cycle and config.get("enable_persistent_notification", False) and not dry_run:
                p_payload = engine.build_persistent_status()
                if p_payload != last_persistent_payload:
                    post_persistent_notification(config, p_payload[0], p_payload[1])
                    last_persistent_payload = p_payload

            time.sleep(loop_sleep)
    finally:
        if config.get("enable_persistent_notification", False) and not dry_run:
            remove_persistent_notification(config)
        if use_wake_lock:
            client.wake_unlock()
        print("Train Monitor stopped.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitor train stations, extended stoppages, and delays on an Amazfit watch."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to train_config.json")
    parser.add_argument("--train", help="Train number to monitor (e.g. 12621, 22646); auto-caches route if missing")
    parser.add_argument("--fetch-route", metavar="TRAIN", help="Download and cache a train's full route JSON and exit")
    parser.add_argument("--no-live", action="store_true", help="Disable live web polling (GPS + timetable + notifications only)")
    parser.add_argument("--persistent", action="store_true", help="Show a silent persistent notification with live train speed")
    parser.add_argument("--no-volume-trigger", action="store_true", help="Disable double Vol+ watch trigger")
    parser.add_argument("--with-notifications", action="store_true", help="Also poll train app notifications (off by default)")
    parser.add_argument("--dry-run", action="store_true", help="Print alerts without pushing to the watch")
    parser.add_argument("--verbose", action="store_true", help="Log polled train status and GPS fixes")
    parser.add_argument("--test", action="store_true", help="Send one sample station alert to the watch")
    parser.add_argument("--check-gps", action="store_true", help="Test termux-location permission and fix")
    parser.add_argument("--check-live", action="store_true", help="Test live train status fetch once")
    parser.add_argument("--timetable", action="store_true", help="Fetch and print the live delayed timetable")
    parser.add_argument("--ping", action="store_true", help="Send one live status checkup alert to the watch")
    parser.add_argument("--checkup-minutes", type=float, help="Override periodic checkup interval in minutes (0=off)")
    parser.add_argument("--dump", action="store_true", help="Print live train app notifications as JSON")
    parser.add_argument("--dump-all", action="store_true", help="Print all live notifications as JSON")
    parser.add_argument("--simulate", action="store_true", help="Run an offline train trip simulation")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config(args.config)
    if args.fetch_route:
        tt = fetch_and_cache_route(args.fetch_route)
        return 0 if tt is not None else 1
    if args.train:
        config["train_number"] = re.sub(r"\D+", "", str(args.train))
        config["route_file"] = f"routes/{config['train_number']}.json"
        # Use separate state/timetable files per train so switching trains never mixes old data
        config["rate_state_file"] = f"live_rate_state_{config['train_number']}.json"
        config["delayed_timetable_file"] = f"delayed_timetable_{config['train_number']}.json"
    if args.no_live:
        config["enable_live_status"] = False
    if args.persistent:
        config["enable_persistent_notification"] = True
    if args.no_volume_trigger:
        config["enable_volume_trigger"] = False
    if args.checkup_minutes is not None:
        config["periodic_checkup_minutes"] = args.checkup_minutes
    if args.with_notifications:
        config["enable_notifications"] = True

    if args.simulate:
        return run_simulation(config)
    if args.check_gps:
        return run_check_gps(config)
    if args.check_live:
        return run_check_live(config, load_timetable_for_config(config))
    if args.timetable:
        return run_show_timetable(config, load_timetable_for_config(config))

    client = TermuxClient(config)
    if args.dump or args.dump_all:
        return run_dump(client, set(config["packages"]), show_all=args.dump_all)
    if args.test:
        return run_test_alert(client, config)
    if args.ping:
        return run_ping(client, config, load_timetable_for_config(config))
    return run_monitor(client, config, dry_run=args.dry_run, verbose=args.verbose)


if __name__ == "__main__":
    raise SystemExit(main())
