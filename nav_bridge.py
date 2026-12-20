#!/usr/bin/env python3
"""Google Maps -> Termux -> Zepp -> Amazfit Zepp OS turn-by-turn bridge."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any, Callable

DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.json")

DEFAULT_CONFIG: dict[str, Any] = {
    "poll_interval_seconds": 1.5,
    "command_timeout_seconds": 5,
    "cooldown_seconds": 8,
    "periodic_update_seconds": 60,
    "end_grace_polls": 3,
    "distance_thresholds_meters": [1000, 500, 200, 100, 50, 20],
    "icon_style": "ascii",
    "include_eta": True,
    "repost_for_buzz": True,
    "combine_title_into_content": True,
    "notification_id": "amazfit_nav",
    "notification_priority": "high",
    "vibrate_phone_pattern": "",
    "sound_on_phone": False,
    "use_wake_lock": True,
    "max_title_length": 40,
    "max_content_length": 120,
    "shorten_road_names": True,
    "packages": ["com.google.android.apps.maps"],
}

ICON_SETS: dict[str, dict[str, str]] = {
    "symbols": {
        "u_turn": "↩",
        "sharp_left": "↙",
        "slight_left": "↖",
        "left": "←",
        "sharp_right": "↘",
        "slight_right": "↗",
        "right": "→",
        "roundabout": "↻",
        "keep_left": "↖",
        "keep_right": "↗",
        "merge": "↑",
        "straight": "↑",
        "arrive": "◎",
        "reroute": "↻",
        "default": "▸",
    },
    "ascii": {
        "u_turn": "U-TURN",
        "sharp_left": "<<< LEFT",
        "slight_left": "< LEFT",
        "left": "<< LEFT",
        "sharp_right": "RIGHT >>>",
        "slight_right": "RIGHT >",
        "right": "RIGHT >>",
        "roundabout": "CIRCLE",
        "keep_left": "< KEEP L",
        "keep_right": "KEEP R >",
        "merge": "^ MERGE",
        "straight": "^ AHEAD",
        "arrive": "* ARRIVE",
        "reroute": "~ REROUTE",
        "default": ">",
    },
    "emoji": {
        "u_turn": "↩️",
        "sharp_left": "↙️",
        "slight_left": "↖️",
        "left": "⬅️",
        "sharp_right": "↘️",
        "slight_right": "↗️",
        "right": "➡️",
        "roundabout": "🔄",
        "keep_left": "↖️",
        "keep_right": "↗️",
        "merge": "⬆️",
        "straight": "⬆️",
        "arrive": "🏁",
        "reroute": "🔄",
        "default": "🧭",
    },
}

UNIT_TO_METERS = {
    "m": 1.0,
    "meter": 1.0,
    "meters": 1.0,
    "metre": 1.0,
    "metres": 1.0,
    "km": 1000.0,
    "kilometer": 1000.0,
    "kilometers": 1000.0,
    "kilometre": 1000.0,
    "kilometres": 1000.0,
    "ft": 0.3048,
    "feet": 0.3048,
    "foot": 0.3048,
    "yd": 0.9144,
    "yds": 0.9144,
    "yard": 0.9144,
    "yards": 0.9144,
    "mi": 1609.344,
    "mile": 1609.344,
    "miles": 1609.344,
}

DISTANCE_RE = re.compile(
    r"(?P<value>\d+(?:[.,]\d+)?)\s*"
    r"(?P<unit>km|kilometres?|kilometers?|mi|miles?|ft|feet|foot|yds?|yards?|m|metres?|meters?)\b",
    re.IGNORECASE,
)

LEADING_IN_DISTANCE_RE = re.compile(
    r"^\s*(?:in\s+)?"
    r"(?P<dist>\d+(?:[.,]\d+)?\s*(?:km|kilometres?|kilometers?|mi|miles?|ft|feet|foot|yds?|yards?|m|metres?|meters?))"
    r"\s*(?:[,·•\-–—:]\s*|\s+)(?P<rest>.*)$",
    re.IGNORECASE,
)

PURE_DISTANCE_RE = re.compile(
    r"^\s*(?P<dist>\d+(?:[.,]\d+)?\s*(?:km|kilometres?|kilometers?|mi|miles?|ft|feet|foot|yds?|yards?|m|metres?|meters?))\s*$",
    re.IGNORECASE,
)

ETA_CHUNK_RE = re.compile(
    r"(?:\b\d+\s*(?:hr|hrs|h|min|mins|m)\b|\b\d{1,2}:\d{2}\s*(?:AM|PM)?\b|\bETA\b|\barrive\b)",
    re.IGNORECASE,
)

NON_NAV_PHRASES = (
    "rate your visit",
    "how was your visit",
    "how was ",
    "share your photos",
    "share photos",
    "write a review",
    "answer a quick question",
    "know this place",
    "your timeline",
    "your contribution",
    "new badge",
    "local guide",
    "traffic on your commute",
    "time to leave",
    "parking location",
)

MANEUVER_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("u_turn", re.compile(r"\b(?:u[\s-]?turn|make a u[\s-]?turn)\b", re.IGNORECASE)),
    ("roundabout", re.compile(r"\b(?:roundabout|traffic circle|rotary)\b", re.IGNORECASE)),
    ("arrive", re.compile(r"\b(?:arrived?|destination is on|your destination|reached)\b", re.IGNORECASE)),
    ("reroute", re.compile(r"\b(?:rerouting|recalculating|searching for gps|gps signal lost)\b", re.IGNORECASE)),
    ("sharp_left", re.compile(r"\bsharp\s+left\b", re.IGNORECASE)),
    ("sharp_right", re.compile(r"\bsharp\s+right\b", re.IGNORECASE)),
    ("slight_left", re.compile(r"\bslight\s+left\b", re.IGNORECASE)),
    ("slight_right", re.compile(r"\bslight\s+right\b", re.IGNORECASE)),
    ("keep_left", re.compile(r"\bkeep\s+left\b", re.IGNORECASE)),
    ("keep_right", re.compile(r"\bkeep\s+right\b", re.IGNORECASE)),
    ("left", re.compile(r"\b(?:turn\s+left|bear\s+left|exit\s+left|left\s+onto|left\s+toward)\b", re.IGNORECASE)),
    ("right", re.compile(r"\b(?:turn\s+right|bear\s+right|exit\s+right|right\s+onto|right\s+toward)\b", re.IGNORECASE)),
    ("merge", re.compile(r"\b(?:merge|take the ramp|take exit|exit onto|take the exit)\b", re.IGNORECASE)),
    ("straight", re.compile(r"\b(?:continue|head|go straight|proceed|follow|stay on)\b", re.IGNORECASE)),
]


@dataclass(frozen=True)
class NavInstruction:
    maneuver: str
    instruction: str
    distance_text: str | None
    distance_meters: float | None
    eta_text: str | None
    maneuver_key: str
    raw_title: str
    raw_content: str


@dataclass(frozen=True)
class FormattedAlert:
    title: str
    content: str
    reason: str


def load_config(path: Path) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"Config file must contain a JSON object: {path}")
        config.update(loaded)
    thresholds = sorted(
        {float(t) for t in config.get("distance_thresholds_meters", []) if float(t) > 0},
        reverse=True,
    )
    config["distance_thresholds_meters"] = thresholds
    if config.get("icon_style") not in ICON_SETS:
        config["icon_style"] = "ascii"
    return config


def clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" \t\r\n·•-–—|,")


def shorten_instruction(text: str) -> str:
    """Keep slash-separated highway/road aliases readable on small watch screens."""
    if "/" not in text:
        return text
    segments = [clean_whitespace(s) for s in text.split("/") if clean_whitespace(s)]
    if len(segments) <= 1:
        return text
    # Preserve the maneuver prefix and primary road name (first segment).
    # e.g. "Turn left onto A Hwy/B Hwy/C Rd" -> "Turn left onto A Hwy"
    return segments[0]


def parse_distance(text: str) -> tuple[str | None, float | None]:
    match = DISTANCE_RE.search(text)
    if not match:
        return None, None
    raw_val = match.group("value").replace(",", ".")
    unit = match.group("unit").lower()
    multiplier = UNIT_TO_METERS.get(unit)
    if multiplier is None:
        return None, None
    try:
        meters = float(raw_val) * multiplier
    except ValueError:
        return None, None
    display_unit = match.group("unit")
    return f"{match.group('value')} {display_unit}", meters


def detect_maneuver(text: str) -> str:
    for name, pattern in MANEUVER_PATTERNS:
        if pattern.search(text):
            return name
    return "default"


def normalize_maneuver_key(maneuver: str, instruction: str) -> str:
    text = instruction.lower()
    text = DISTANCE_RE.sub("", text)
    text = re.sub(r"^\s*in\s*[,:\s]*", "", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return f"{maneuver}:{text}"


def truncate(text: str, max_len: int) -> str:
    if max_len <= 0 or len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    return text[: max_len - 1].rstrip() + "…"


def _is_non_nav_text(combined_lower: str) -> bool:
    return any(phrase in combined_lower for phrase in NON_NAV_PHRASES)


def _extract_eta(
    sub_text: str,
    title: str,
    content: str,
    turn_distance_text: str | None = None,
) -> str | None:
    if sub_text:
        cleaned = clean_whitespace(sub_text)
        if cleaned:
            return cleaned
    norm_turn_dist = clean_whitespace(turn_distance_text).lower() if turn_distance_text else ""
    for candidate in (title, content):
        if "·" in candidate:
            parts = [clean_whitespace(p) for p in candidate.split("·") if clean_whitespace(p)]
            eta_parts = [
                p
                for p in parts
                if (ETA_CHUNK_RE.search(p) or DISTANCE_RE.fullmatch(p))
                and not detect_has_maneuver(p)
                and p.lower() != norm_turn_dist
            ]
            if eta_parts:
                return " · ".join(eta_parts)
    return None


def detect_has_maneuver(text: str) -> bool:
    return detect_maneuver(text) != "default"


def parse_maps_notification(
    notif: dict[str, Any],
    allowed_packages: set[str],
) -> NavInstruction | None:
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

    combined = f"{title} {content} {sub_text}".strip()
    combined_lower = combined.lower()
    if _is_non_nav_text(combined_lower):
        return None

    # Split title if it carries middot-separated parts, e.g.:
    #   "5.4 km · Turn left onto MG Road"
    #   "450 m · 14 min · 5.2 km"
    title_main = title
    title_extra_eta = ""
    title_inline_instruction = ""
    if "·" in title:
        parts = [clean_whitespace(p) for p in title.split("·") if clean_whitespace(p)]
        if parts:
            title_main = parts[0]
            eta_bits: list[str] = []
            instr_bits: list[str] = []
            for p in parts[1:]:
                if (ETA_CHUNK_RE.search(p) or DISTANCE_RE.fullmatch(p)) and not detect_has_maneuver(p):
                    eta_bits.append(p)
                else:
                    instr_bits.append(p)
            if eta_bits:
                title_extra_eta = " · ".join(eta_bits)
            if instr_bits:
                title_inline_instruction = " · ".join(instr_bits)

    if not content and title_inline_instruction:
        content = title_inline_instruction

    distance_text: str | None = None
    distance_meters: float | None = None
    instruction = ""

    pure_title = PURE_DISTANCE_RE.match(title_main)
    pure_content = PURE_DISTANCE_RE.match(content)

    if pure_title and content:
        # Variant A: title="200 m", content="Turn left onto MG Road"
        distance_text, distance_meters = parse_distance(pure_title.group("dist"))
        instruction = content
    elif pure_content and title_main:
        # Variant B: title="Turn left onto MG Road", content="200 m"
        distance_text, distance_meters = parse_distance(pure_content.group("dist"))
        instruction = title_main
    else:
        lead_title = LEADING_IN_DISTANCE_RE.match(title_main)
        lead_content = LEADING_IN_DISTANCE_RE.match(content)
        if lead_title and lead_title.group("rest") and detect_has_maneuver(lead_title.group("rest")):
            # Variant C: title="In 150 m, turn right onto Anna Salai"
            distance_text, distance_meters = parse_distance(lead_title.group("dist"))
            instruction = lead_title.group("rest")
            if content and content.lower() not in instruction.lower() and not ETA_CHUNK_RE.search(content):
                instruction = f"{instruction} · {content}"
        elif lead_content and lead_content.group("rest"):
            # Variant D: content="200 m · Turn left onto MG Road"
            distance_text, distance_meters = parse_distance(lead_content.group("dist"))
            instruction = lead_content.group("rest")
            if title_main and not ETA_CHUNK_RE.search(title_main) and title_main.lower() not in instruction.lower():
                if detect_has_maneuver(title_main) and not detect_has_maneuver(instruction):
                    instruction = f"{title_main} · {instruction}"
        else:
            # Fallback: use whichever has maneuver text, else combine cleanly
            if detect_has_maneuver(content):
                instruction = content
                distance_text, distance_meters = parse_distance(title_main)
                if distance_text is None:
                    distance_text, distance_meters = parse_distance(content)
            elif detect_has_maneuver(title_main):
                instruction = title_main
                distance_text, distance_meters = parse_distance(content)
                if distance_text is None:
                    distance_text, distance_meters = parse_distance(title_main)
                if content and distance_text != content and not ETA_CHUNK_RE.search(content):
                    instruction = f"{title_main} · {content}"
            else:
                ongoing = notif.get("ongoing")
                if ongoing is True and (title_main or content):
                    instruction = content or title_main
                    distance_text, distance_meters = parse_distance(title_main)
                    if distance_text is None:
                        distance_text, distance_meters = parse_distance(content)
                else:
                    return None

    instruction = clean_whitespace(instruction)
    if not instruction:
        return None
    if instruction[0].islower():
        instruction = instruction[0].upper() + instruction[1:]

    maneuver = detect_maneuver(f"{instruction} {title_main}")
    is_nav_group = str(notif.get("group") or "") == "navigation_status_notification_group"
    has_nav_signal = (
        maneuver != "default"
        or distance_meters is not None
        or notif.get("ongoing") is True
        or is_nav_group
    )
    if not has_nav_signal:
        return None

    eta_text = _extract_eta(sub_text or title_extra_eta, title, content, distance_text)
    maneuver_key = normalize_maneuver_key(maneuver, instruction)
    return NavInstruction(
        maneuver=maneuver,
        instruction=instruction,
        distance_text=distance_text,
        distance_meters=distance_meters,
        eta_text=eta_text,
        maneuver_key=maneuver_key,
        raw_title=title,
        raw_content=content,
    )


def pick_best_nav_instruction(
    notifications: list[dict[str, Any]],
    allowed_packages: set[str],
) -> NavInstruction | None:
    candidates: list[tuple[int, NavInstruction]] = []
    for notif in notifications:
        if not isinstance(notif, dict):
            continue
        parsed = parse_maps_notification(notif, allowed_packages)
        if parsed is None:
            continue
        score = 0
        if str(notif.get("group") or "") == "navigation_status_notification_group":
            score += 5
        if notif.get("ongoing") is True:
            score += 4
        if parsed.maneuver != "default":
            score += 3
        if parsed.distance_meters is not None:
            score += 2
        if parsed.eta_text:
            score += 1
        candidates.append((score, parsed))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def format_alert(
    nav: NavInstruction,
    config: dict[str, Any],
    reason: str,
) -> FormattedAlert:
    icons = ICON_SETS[config["icon_style"]]
    icon = icons.get(nav.maneuver, icons["default"])

    if nav.distance_text:
        sep = " | " if config["icon_style"] == "ascii" else " "
        title = f"{icon}{sep}{nav.distance_text}"
    else:
        title = f"{icon} {nav.instruction}"
    title = truncate(clean_whitespace(title), int(config["max_title_length"]))

    body = nav.instruction
    if config.get("shorten_road_names", True):
        body = shorten_instruction(body)
    if config.get("include_eta") and nav.eta_text:
        # Avoid duplicating ETA if already present in instruction
        if nav.eta_text.lower() not in body.lower():
            body = f"{body}\n{nav.eta_text}"
    content = truncate(body.strip(), int(config["max_content_length"]))
    return FormattedAlert(title=title, content=content, reason=reason)


class AlertEngine:
    """Decides when to push a watch alert to avoid spam while keeping turns timely."""

    def __init__(self, config: dict[str, Any], clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self.clock = clock
        self.thresholds: list[float] = list(config["distance_thresholds_meters"])
        self.cooldown: float = float(config["cooldown_seconds"])
        self.periodic_update: float = max(0.0, float(config.get("periodic_update_seconds", 0)))
        self.end_grace_polls: int = max(1, int(config["end_grace_polls"]))

        self.nav_active = False
        self.last_maneuver_key: str | None = None
        self.last_bucket: float = math.inf
        self.last_alert_time: float = -math.inf
        self.missing_polls = 0

    def _bucket_for_distance(self, meters: float | None) -> float:
        if meters is None or not self.thresholds:
            return math.inf
        # Thresholds are sorted descending, e.g. [1000, 500, 200, 100, 50, 20]
        smallest_matching = math.inf
        for threshold in self.thresholds:
            if meters <= threshold:
                smallest_matching = threshold
        if meters < self.thresholds[-1]:
            return 0.0
        return smallest_matching

    def process(self, nav: NavInstruction | None) -> tuple[FormattedAlert | None, bool]:
        """Return (alert_to_send, should_clear_watch_notification)."""
        if nav is None:
            if not self.nav_active:
                return None, False
            self.missing_polls += 1
            if self.missing_polls >= self.end_grace_polls:
                self.reset()
                return None, True
            return None, False

        self.missing_polls = 0
        now = self.clock()
        bucket = self._bucket_for_distance(nav.distance_meters)
        elapsed = now - self.last_alert_time

        reason: str | None = None
        if not self.nav_active:
            reason = "nav_started"
        elif nav.maneuver_key != self.last_maneuver_key:
            reason = "maneuver_changed"
        elif bucket < self.last_bucket:
            effective_cooldown = (
                min(self.cooldown, max(3.0, self.cooldown / 2.0))
                if nav.distance_meters is not None and nav.distance_meters <= 50.0
                else self.cooldown
            )
            if elapsed >= effective_cooldown:
                reason = f"threshold_{int(bucket)}m"
        elif self.periodic_update > 0 and elapsed >= self.periodic_update:
            reason = f"periodic_{int(self.periodic_update)}s"

        self.nav_active = True
        if reason is None:
            return None, False

        self.last_maneuver_key = nav.maneuver_key
        self.last_bucket = bucket
        self.last_alert_time = now
        return format_alert(nav, self.config, reason), False

    def reset(self) -> None:
        self.nav_active = False
        self.last_maneuver_key = None
        self.last_bucket = math.inf
        self.last_alert_time = -math.inf
        self.missing_polls = 0


class TermuxAPIError(RuntimeError):
    """Raised when Termux:API is unavailable, timed out, or missing permissions."""


class TermuxClient:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.timeout = float(config["command_timeout_seconds"])
        self.notif_id = str(config["notification_id"])

    def _run(self, cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout if timeout is None else timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise TermuxAPIError(
                f"Command '{cmd[0]}' not found. Install the Termux:API package in Termux."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise TermuxAPIError(
                f"'{cmd[0]}' timed out. Ensure the Termux:API Android app (matching F-Droid/GitHub build) "
                "is installed, exempt from battery optimization, and granted Notification Access."
            ) from exc

    def list_notifications(self) -> list[dict[str, Any]]:
        proc = self._run(["termux-notification-list"])
        if proc.returncode != 0:
            err = proc.stderr.strip() or f"exit code {proc.returncode}"
            raise TermuxAPIError(f"termux-notification-list failed: {err}")
        raw = proc.stdout.strip()
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TermuxAPIError(f"Invalid JSON from termux-notification-list: {exc}") from exc
        if not isinstance(data, list):
            raise TermuxAPIError("Unexpected output from termux-notification-list (expected JSON array).")
        return data

    def remove_notification(self) -> None:
        try:
            self._run(["termux-notification-remove", self.notif_id])
        except TermuxAPIError:
            pass

    def post_notification(self, alert: FormattedAlert) -> None:
        if self.config.get("repost_for_buzz"):
            self.remove_notification()
            time.sleep(0.15)
        content = alert.content.strip()
        if self.config.get("combine_title_into_content", True) and alert.title:
            if not content:
                content = alert.title
            elif not content.startswith(alert.title):
                content = f"{alert.title}\n{content}"
        cmd = [
            "termux-notification",
            "--id",
            self.notif_id,
            "--title",
            alert.title,
            "--content",
            content,
            "--priority",
            str(self.config.get("notification_priority", "high")),
        ]
        if self.config.get("sound_on_phone"):
            cmd.append("--sound")
        vibrate = str(self.config.get("vibrate_phone_pattern") or "").strip()
        if vibrate:
            cmd.extend(["--vibrate", vibrate])
        proc = self._run(cmd)
        if proc.returncode != 0:
            err = proc.stderr.strip() or f"exit code {proc.returncode}"
            raise TermuxAPIError(f"termux-notification failed: {err}")

    def wake_lock(self) -> None:
        try:
            self._run(["termux-wake-lock"], timeout=3.0)
        except TermuxAPIError:
            pass

    def wake_unlock(self) -> None:
        try:
            self._run(["termux-wake-unlock"], timeout=3.0)
        except TermuxAPIError:
            pass


def print_setup_hint(error: TermuxAPIError) -> None:
    print(f"\n[ERROR] {error}\n", file=sys.stderr)
    print("Quick fix checklist:", file=sys.stderr)
    print("  1. Install the Termux:API app from the same source as Termux (F-Droid or GitHub).", file=sys.stderr)
    print("  2. Android Settings -> Special app access -> Notification access -> enable Termux:API.", file=sys.stderr)
    print("  3. Disable battery optimization for both Termux and Termux:API.", file=sys.stderr)
    print("  4. In the Zepp app -> Notifications -> App alerts -> enable Termux:API (turn off Google Maps).", file=sys.stderr)


def run_dump(client: TermuxClient, allowed_packages: set[str], show_all: bool) -> int:
    try:
        notifications = client.list_notifications()
    except TermuxAPIError as exc:
        print_setup_hint(exc)
        return 1
    filtered = (
        notifications
        if show_all
        else [n for n in notifications if str(n.get("packageName", "")).strip() in allowed_packages]
    )
    print(json.dumps(filtered, indent=2, ensure_ascii=False))
    return 0


def run_test_alert(client: TermuxClient, config: dict[str, Any]) -> int:
    sample = NavInstruction(
        maneuver="left",
        instruction="Turn left onto MG Road",
        distance_text="200 m",
        distance_meters=200.0,
        eta_text="12 min · 4.5 km",
        maneuver_key="left:turn left onto mg road",
        raw_title="200 m",
        raw_content="Turn left onto MG Road",
    )
    alert = format_alert(sample, config, "test")
    print(f"Sending test watch alert:\n  Title:   {alert.title}\n  Content: {alert.content}")
    try:
        client.post_notification(alert)
    except TermuxAPIError as exc:
        print_setup_hint(exc)
        return 1
    print("Sent! Check your Amazfit watch (Zepp must allow Termux:API notifications).")
    return 0


def run_simulation(config: dict[str, Any]) -> int:
    allowed = set(config["packages"])
    fake_now = [0.0]
    engine = AlertEngine(config, clock=lambda: fake_now[0])
    steps: list[tuple[float, list[dict[str, Any]]]] = [
        (0, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "850 m", "content": "Turn left onto MG Road", "subText": "14 min · 5.2 km"}]),
        (3, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "760 m", "content": "Turn left onto MG Road", "subText": "13 min · 5.1 km"}]),
        (10, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "480 m", "content": "Turn left onto MG Road", "subText": "13 min · 4.8 km"}]),
        (15, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "180 m", "content": "Turn left onto MG Road", "subText": "12 min · 4.5 km"}]),
        (25, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "90 m", "content": "Turn left onto MG Road", "subText": "12 min · 4.4 km"}]),
        (30, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "40 m", "content": "Turn left onto MG Road", "subText": "12 min · 4.4 km"}]),
        (36, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "In 300 m, turn right onto Anna Salai", "content": "11 min · 4.1 km"}]),
        (42, [{"packageName": "com.google.android.apps.maps", "ongoing": True, "title": "Rate your visit to Coffee Shop", "content": "Tap to review"}]),
        (44, []),
        (46, []),
        (48, []),
    ]
    print(f"Simulating Google Maps navigation (icon_style={config['icon_style']}):\n")
    for t, notifs in steps:
        fake_now[0] = t
        nav = pick_best_nav_instruction(notifs, allowed)
        alert, clear = engine.process(nav)
        if alert:
            body_one_line = alert.content.replace("\n", " | ")
            print(f"[t={t:2.0f}s] ALERT ({alert.reason}): {alert.title}  --  {body_one_line}")
        elif clear:
            print(f"[t={t:2.0f}s] CLEAR (navigation ended)")
        else:
            raw_desc = notifs[0]["title"] if notifs else "(none)"
            print(f"[t={t:2.0f}s] skip  ({raw_desc})")
    return 0


def run_bridge(client: TermuxClient, config: dict[str, Any], dry_run: bool, verbose: bool) -> int:
    allowed = set(config["packages"])
    poll_interval = max(0.5, float(config["poll_interval_seconds"]))
    engine = AlertEngine(config)
    stop = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    # Probe Termux:API once before entering the loop
    try:
        client.list_notifications()
    except TermuxAPIError as exc:
        print_setup_hint(exc)
        return 1

    use_wake_lock = bool(config.get("use_wake_lock")) and not dry_run
    if use_wake_lock:
        client.wake_lock()

    print(
        f"Amazfit Nav Bridge running (poll={poll_interval}s, icons={config['icon_style']}, "
        f"dry_run={dry_run}). Press Ctrl+C to stop."
    )
    consecutive_errors = 0
    try:
        while not stop:
            try:
                notifications = client.list_notifications()
                consecutive_errors = 0
            except TermuxAPIError as exc:
                consecutive_errors += 1
                if consecutive_errors == 1 or consecutive_errors % 10 == 0:
                    print(f"[WARN] {exc}", file=sys.stderr)
                time.sleep(min(10.0, poll_interval * 2))
                continue

            nav = pick_best_nav_instruction(notifications, allowed)
            alert, should_clear = engine.process(nav)

            if alert:
                body_one_line = alert.content.replace("\n", " | ")
                print(f"[{time.strftime('%H:%M:%S')}] {alert.reason}: {alert.title} -- {body_one_line}")
                if not dry_run:
                    try:
                        client.post_notification(alert)
                    except TermuxAPIError as exc:
                        print(f"[WARN] {exc}", file=sys.stderr)
            elif should_clear:
                print(f"[{time.strftime('%H:%M:%S')}] Navigation ended -> clearing watch notification.")
                if not dry_run:
                    client.remove_notification()
            elif verbose and nav:
                print(
                    f"[{time.strftime('%H:%M:%S')}] (skip) dist={nav.distance_text} "
                    f"maneuver={nav.maneuver} text={nav.instruction}"
                )

            time.sleep(poll_interval)
    finally:
        if not dry_run:
            client.remove_notification()
        if use_wake_lock:
            client.wake_unlock()
        print("Amazfit Nav Bridge stopped.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Forward clean, throttled Google Maps navigation alerts to an Amazfit watch via Termux:API + Zepp."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--icon-style", choices=sorted(ICON_SETS.keys()), help="Override icon style")
    parser.add_argument("--poll", type=float, help="Override poll interval in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Read notifications but do not post alerts")
    parser.add_argument("--verbose", action="store_true", help="Log skipped navigation updates")
    parser.add_argument("--test", action="store_true", help="Send one sample navigation alert to the watch")
    parser.add_argument("--dump", action="store_true", help="Print live Google Maps notifications as JSON")
    parser.add_argument("--dump-all", action="store_true", help="Print all live notifications as JSON")
    parser.add_argument("--simulate", action="store_true", help="Run an offline navigation simulation")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config(args.config)
    if args.icon_style:
        config["icon_style"] = args.icon_style
    if args.poll is not None:
        config["poll_interval_seconds"] = args.poll

    if args.simulate:
        return run_simulation(config)

    client = TermuxClient(config)
    if args.dump or args.dump_all:
        return run_dump(client, set(config["packages"]), show_all=args.dump_all)
    if args.test:
        return run_test_alert(client, config)
    return run_bridge(client, config, dry_run=args.dry_run, verbose=args.verbose)


if __name__ == "__main__":
    raise SystemExit(main())
