#!/usr/bin/env python3
"""Unit tests for train_monitor."""

from datetime import datetime
import io
from pathlib import Path
import tempfile
import unittest
import urllib.error

import train_monitor as tm


TRAIN_PKG = "com.whereismytrain.android"


class TestTrainParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.allowed = {TRAIN_PKG}

    def test_arrived_station_with_platform_and_delay(self) -> None:
        notif = {
            "packageName": TRAIN_PKG,
            "ongoing": True,
            "title": "At Vijayawada Jn (BZA)",
            "content": "PF 4 · Delayed by 25 min · Dep 02:15",
        }
        status = tm.parse_train_notification(notif, self.allowed)
        self.assertIsNotNone(status)
        assert status is not None
        self.assertEqual(status.state, "arrived")
        self.assertEqual(status.station, "Vijayawada Jn (BZA)")
        self.assertEqual(status.station_key, "vijayawada jn")
        self.assertEqual(status.platform, "PF 4")
        self.assertEqual(status.delay_minutes, 25)

    def test_delay_hours_and_minutes(self) -> None:
        self.assertEqual(tm.parse_delay_minutes("Delayed by 1 hr 15 min"), 75)
        self.assertEqual(tm.parse_delay_minutes("Late by 2h"), 120)
        self.assertEqual(tm.parse_delay_minutes("12 min late"), 12)
        self.assertEqual(tm.parse_delay_minutes("Running on time"), 0)

    def test_km_to_next_station(self) -> None:
        notif = {
            "packageName": TRAIN_PKG,
            "ongoing": True,
            "title": "5.2 km to Katpadi Jn (KPD)",
            "content": "Late by 10 min",
        }
        status = tm.parse_train_notification(notif, self.allowed)
        self.assertIsNotNone(status)
        assert status is not None
        self.assertEqual(status.state, "approaching")
        self.assertEqual(status.station, "Katpadi Jn (KPD)")
        self.assertAlmostEqual(status.distance_km or 0, 5.2)
        self.assertEqual(status.delay_minutes, 10)

    def test_ignores_promo_and_other_packages(self) -> None:
        promo = {
            "packageName": TRAIN_PKG,
            "ongoing": False,
            "title": "Rate us on Play Store",
            "content": "Share feedback",
        }
        other = {
            "packageName": "com.whatsapp",
            "ongoing": False,
            "title": "At Katpadi Jn",
            "content": "Late by 10 min",
        }
        self.assertIsNone(tm.parse_train_notification(promo, self.allowed))
        self.assertIsNone(tm.parse_train_notification(other, self.allowed))

    def test_ignores_generic_to_clause(self) -> None:
        notif = {
            "packageName": TRAIN_PKG,
            "ongoing": True,
            "title": "12621 Express",
            "content": "Delayed to 20 min",
        }
        status = tm.parse_train_notification(notif, self.allowed)
        # Should not mistake "20 min" as a station name
        self.assertTrue(status is None or status.station is None)


class TestTrainAlertEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.now = [0.0]
        self.cfg = dict(tm.DEFAULT_CONFIG)
        self.cfg["extended_stop_minutes"] = 5
        self.cfg["delay_jump_minutes"] = 5
        self.cfg["delay_cooldown_seconds"] = 300
        self.cfg["stop_repeat_minutes"] = 10
        self.engine = tm.TrainAlertEngine(self.cfg, clock=lambda: self.now[0])

    def test_every_station_and_delay_jump(self) -> None:
        # Minor 3 min delay -> no delay buzz
        s1 = tm.TrainStatus("running", "Arakkonam Jn", "arakkonam jn", 3, None, 20.0, "", "")
        self.assertEqual(self.engine.process_status(s1), [])

        # Arrived at Arakkonam with 6 min delay -> DELAY + STATION
        self.now[0] = 60.0
        s2 = tm.TrainStatus("arrived", "Arakkonam Jn", "arakkonam jn", 6, "PF 2", None, "", "")
        alerts = self.engine.process_status(s2)
        reasons = [a.reason for a in alerts]
        self.assertIn("delay_increased", reasons)
        self.assertIn("station_arrived", reasons)

        # Duplicate poll at same station -> no duplicate buzz
        self.now[0] = 90.0
        self.assertEqual(self.engine.process_status(s2), [])

        # Next station arrives with 12 min delay (+6m jump) -> both fire
        self.now[0] = 600.0
        s3 = tm.TrainStatus("arrived", "Katpadi Jn", "katpadi jn", 12, "PF 1", None, "", "")
        alerts = self.engine.process_status(s3)
        reasons = [a.reason for a in alerts]
        self.assertIn("delay_increased", reasons)
        self.assertIn("station_arrived", reasons)

        # Back on time requires 2 consecutive zero readings (anti-flicker)
        self.now[0] = 900.0
        s4 = tm.TrainStatus("running", "Jolarpettai", "jolarpettai", 0, None, None, "", "")
        self.assertEqual(self.engine.process_status(s4), [])
        self.now[0] = 930.0
        alerts = self.engine.process_status(s4)
        self.assertEqual([a.reason for a in alerts], ["back_on_time"])

    def test_gps_extended_stop_and_resume(self) -> None:
        # Initial anchor
        self.assertEqual(self.engine.process_gps(tm.GPSFix(13.05, 79.50, 20, "gps", 0.0)), [])
        # 4 min later, still within 150m -> not extended yet
        self.assertEqual(self.engine.process_gps(tm.GPSFix(13.0501, 79.5001, 20, "gps", 240.0)), [])
        # 5.5 min later -> extended stoppage alert!
        alerts = self.engine.process_gps(tm.GPSFix(13.0501, 79.5001, 20, "gps", 330.0))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].reason, "extended_stop_gps")
        self.assertIn("STOPPED", alerts[0].title)
        # 2 min later -> no repeat yet
        self.assertEqual(self.engine.process_gps(tm.GPSFix(13.0501, 79.5001, 20, "gps", 450.0)), [])
        # Moved >150m -> MOVING resume alert
        alerts = self.engine.process_gps(tm.GPSFix(13.0600, 79.5000, 20, "gps", 500.0))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].reason, "train_resumed")
        self.assertIn("MOVING", alerts[0].title)

    def test_ignores_inaccurate_gps_fix(self) -> None:
        self.assertEqual(self.engine.process_gps(tm.GPSFix(13.05, 79.50, 20, "gps", 0.0)), [])
        # 1200m accuracy cell fix should be ignored
        self.assertEqual(self.engine.process_gps(tm.GPSFix(13.05, 79.50, 1200, "network", 400.0)), [])

    def test_notif_stoppage_fallback_without_gps(self) -> None:
        s_arr = tm.TrainStatus("arrived", "Gudur Jn", "gudur jn", 0, "PF 1", None, "", "")
        alerts = self.engine.process_status(s_arr)
        self.assertEqual([a.reason for a in alerts], ["station_arrived"])

        self.now[0] = 310.0  # >5 min still at station
        alerts = self.engine.process_status(s_arr)
        self.assertEqual([a.reason for a in alerts], ["extended_stop_notif"])
        self.assertIn("STOPPED | 5 min", alerts[0].title)

    def test_no_duplicate_stop_alert_when_notif_and_gps_trigger_together(self) -> None:
        s_arr = tm.TrainStatus("arrived", "Arakkonam Jn", "arakkonam jn", 0, "PF 3", None, "", "")
        self.engine.process_status(s_arr)
        self.engine.process_gps(tm.GPSFix(13.0840, 79.6700, 20, "gps", 0.0))

        self.now[0] = 320.0
        notif_alerts = self.engine.process_status(s_arr)
        gps_alerts = self.engine.process_gps(tm.GPSFix(13.0841, 79.6701, 20, "gps", 320.0))
        combined = notif_alerts + gps_alerts
        stop_reasons = [a.reason for a in combined if "stop" in a.reason]
        self.assertEqual(len(stop_reasons), 1)


class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeResponse:
    def __init__(self, body: str, headers: dict | None = None) -> None:
        self._bytes = body.encode("utf-8")
        self.headers = _FakeHeaders(headers or {})

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


SAMPLE_CONFIRMTKT_HTML = """
<html><body>
<select><option value="Gudur-Jn-GDR">Gudur Jn</option></select>
<div>Train departed from MANUBOLU | Last Updated: 20 Dec 2026 01:46</div>
<table>
  <tr><td>Gudur Jn</td><td>Delay by 25 min</td><td>Day 2</td><td>20-Dec</td><td>01:38</td><td>01:40</td><td>Delay by 25 min</td></tr>
  <tr><td>MANUBOLU</td><td>Delay by 24 min</td><td>Day 2</td><td>20-Dec</td><td>01:46</td><td>01:46</td><td>Delay by 24 min</td></tr>
  <tr><td>Nellore</td><td>Delay by 29 min</td><td>Day 2</td><td>20-Dec</td><td>02:13</td><td>02:14</td><td>Delay by 29 min</td></tr>
</table>
</body></html>
"""


SAMPLE_RAILYATRI_HTML = """
<html><body>
<script id="__NEXT_DATA__" type="application/json">
{"props":{"pageProps":{"ltsData":{
  "success": true,
  "status": "T",
  "at_src": false,
  "at_dstn": false,
  "current_station_name": "KONDAPALLI~",
  "delay": 29,
  "platform_number": 2,
  "ahead_distance": 14,
  "next_stoppage_info": {
    "next_stoppage": "KHAMMAM",
    "next_stoppage_delay": 15
  }
}}}}
</script>
</body></html>
"""


class TestRouteAndRateLimits(unittest.TestCase):
    def test_22646_route_file_loaded_with_all_coords(self) -> None:
        tt = tm.RouteTimetable.from_file(Path(__file__).with_name("routes") / "22646.json")
        self.assertIsNotNone(tt)
        assert tt is not None
        self.assertEqual(len(tt.stations), 49)
        self.assertTrue(all(s.lat is not None and s.lon is not None for s in tt.stations))
        # Estimate delay past midnight wrap
        gdr = next(s for s in tt.stations if s.code == "GDR")
        self.assertEqual(tt.estimate_delay_minutes(gdr, datetime(2026, 12, 20, 1, 38)), 25)
        # Sunday 01:50 AM should pick Day-2 station (NLR), not Day-1 origin (TVCN)
        est = tt.estimate_current_station(datetime(2026, 12, 20, 1, 50))
        self.assertIsNotNone(est)
        assert est is not None
        self.assertEqual(est.sch_arr_day, 2)
        self.assertIn(est.code, {"GDR", "NLR"})

    def test_parse_confirmtkt_html(self) -> None:
        status = tm.parse_confirmtkt_html(SAMPLE_CONFIRMTKT_HTML)
        self.assertIsNotNone(status)
        assert status is not None
        self.assertEqual(status.state, "departed")
        self.assertEqual(status.station, "Manubolu")
        self.assertEqual(status.delay_minutes, 24)

    def test_parse_railyatri_html(self) -> None:
        status = tm.parse_railyatri_html(SAMPLE_RAILYATRI_HTML)
        self.assertIsNotNone(status)
        assert status is not None
        self.assertEqual(status.state, "departed")
        self.assertEqual(status.station, "Kondapalli")
        self.assertEqual(status.delay_minutes, 15)
        self.assertEqual(status.platform, "PF 2")
        self.assertAlmostEqual(status.distance_km or 0, 14.0)

    def test_network_stop_radius_handles_cell_tower_bounce(self) -> None:
        cfg = dict(tm.DEFAULT_CONFIG)
        cfg["extended_stop_minutes"] = 5
        cfg["network_stop_radius_meters"] = 450
        engine = tm.TrainAlertEngine(cfg, clock=lambda: 0.0)
        # Anchor at Madhira
        self.assertEqual(engine.process_gps(tm.GPSFix(16.9214, 80.3650, 200, "network", 0.0)), [])
        # ~300m cell-tower bounce after 6 min should STILL trigger STOPPED
        alerts = engine.process_gps(tm.GPSFix(16.9240, 80.3650, 200, "network", 360.0))
        self.assertEqual([a.reason for a in alerts], ["extended_stop_gps"])

    def test_gps_station_match_dedups_with_live_arrival(self) -> None:
        tt = tm.RouteTimetable.from_file(Path(__file__).with_name("routes") / "22646.json")
        assert tt is not None
        nlr = next(s for s in tt.stations if s.code == "NLR")
        assert nlr.lat is not None and nlr.lon is not None

        cfg = dict(tm.DEFAULT_CONFIG)
        cfg["station_radius_meters"] = 600
        engine = tm.TrainAlertEngine(cfg, timetable=tt, clock=lambda: 0.0)

        gps_alerts = engine.process_gps(tm.GPSFix(nlr.lat, nlr.lon, 150, "network", 0.0))
        self.assertIn("station_arrived", [a.reason for a in gps_alerts])
        arr = next(a for a in gps_alerts if a.reason == "station_arrived")
        self.assertIn("Nellore", arr.title)

        # Live arrival for same station should NOT double-buzz
        live_arr = tm.TrainStatus("arrived", "Nellore", "nellore", 25, None, None, "", "")
        live_alerts = engine.process_status(live_arr)
        self.assertNotIn("station_arrived", [a.reason for a in live_alerts])

    def test_state_name_in_alerts_and_border_crossing(self) -> None:
        tt = tm.RouteTimetable.from_file(Path(__file__).with_name("routes") / "22646.json")
        assert tt is not None
        self.assertTrue(all(s.state for s in tt.stations))
        bza = next(s for s in tt.stations if s.code == "BZA")
        kmt = next(s for s in tt.stations if s.code == "KMT")
        assert bza.lat is not None and bza.lon is not None
        assert kmt.lat is not None and kmt.lon is not None

        cfg = dict(tm.DEFAULT_CONFIG)
        cfg["alert_on_state_change"] = True
        engine = tm.TrainAlertEngine(cfg, timetable=tt, clock=lambda: 0.0)

        a1 = engine.process_gps(tm.GPSFix(bza.lat, bza.lon, 150, "network", 0.0))
        st1 = next(a for a in a1 if a.reason == "state_entered")
        self.assertEqual(st1.title, "STATE | Andhra Pradesh")
        arr1 = next(a for a in a1 if a.reason == "station_arrived")
        self.assertIn("Andhra Pradesh", arr1.content)

        # Crossing into Telangana triggers STATE | Telangana
        a2 = engine.process_gps(tm.GPSFix(kmt.lat, kmt.lon, 150, "network", 600.0))
        st2 = next(a for a in a2 if a.reason == "state_entered")
        self.assertEqual(st2.title, "STATE | Telangana")
        self.assertIn("Andhra Pradesh -> Telangana", st2.content)
        arr2 = next(a for a in a2 if a.reason == "station_arrived")
        self.assertIn("Telangana", arr2.content)

    def test_rate_limiter_rotation_cache_retry_after_and_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "rate.json"
            now = [1000.0]
            seen_hosts: list[str] = []

            def fake_open(req, timeout=10):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                seen_hosts.append("railyatri" if "railyatri" in url else "confirmtkt")
                call_num = len(seen_hosts)
                if call_num == 3:
                    raise urllib.error.HTTPError(
                        url, 429, "Too Many Requests",
                        _FakeHeaders({"Retry-After": "600"}), io.BytesIO(b""),
                    )
                if call_num == 4:
                    return _FakeResponse("<html>Please verify you are human (captcha)</html>")
                if "railyatri" in url:
                    return _FakeResponse(SAMPLE_RAILYATRI_HTML)
                return _FakeResponse(SAMPLE_CONFIRMTKT_HTML)

            cfg = dict(tm.DEFAULT_CONFIG)
            cfg["enable_rate_limits"] = True
            cfg["live_providers"] = ["confirmtkt", "railyatri"]
            cfg["live_poll_interval_seconds"] = 90
            cfg["live_cache_seconds"] = 120
            cfg["max_live_requests_per_hour"] = 10
            cfg["max_provider_requests_per_hour"] = 6
            client = tm.RateLimitedLiveClient(
                cfg,
                state_path=state_path,
                clock=lambda: now[0],
                rng=lambda _a, _b: 0.0,
                opener=fake_open,
            )
            self.assertGreaterEqual(client.min_interval_s, 90.0)

            # 1st call -> confirmtkt
            st1, note1 = client.fetch_status()
            self.assertEqual(note1, "live_ok:confirmtkt")
            self.assertIsNotNone(st1)

            # Cache hit -> no HTTP call
            now[0] += 30.0
            st_c, note_c = client.fetch_status()
            self.assertEqual(note_c, "cache_fresh")
            self.assertIsNotNone(st_c)
            self.assertEqual(len(seen_hosts), 1)

            # 2nd HTTP call rotates to railyatri
            now[0] += 150.0
            st2, note2 = client.fetch_status()
            self.assertEqual(note2, "live_ok:railyatri")
            self.assertIsNotNone(st2)
            self.assertEqual(seen_hosts, ["confirmtkt", "railyatri"])

            # 3rd HTTP call rotates back to confirmtkt -> gets 429 Retry-After: 600
            now[0] += 180.0
            st3, note3 = client.fetch_status()
            self.assertIsNone(st3)
            self.assertIn("confirmtkt:http_429_retry_after_600s", note3)

            # 4th HTTP call skips backed-off confirmtkt -> tries railyatri -> gets captcha -> circuit opens
            now[0] += 180.0
            _, note4 = client.fetch_status()
            self.assertEqual(note4, "railyatri:anti_bot_circuit_open")

            # Both providers now paused
            now[0] += 180.0
            _, note5 = client.fetch_status()
            self.assertTrue(note5.startswith("all_providers_paused"))
            self.assertEqual(len(seen_hosts), 4)

    def test_scheduled_departed_station_still_pings_with_next_stop(self) -> None:
        tt = tm.RouteTimetable.from_file(Path(__file__).with_name("routes") / "22646.json")
        assert tt is not None
        cfg = dict(tm.DEFAULT_CONFIG)
        engine = tm.TrainAlertEngine(cfg, timetable=tt, clock=lambda: 0.0)
        engine.update_delayed_timetable([
            tm.TimetableEntry("Khammam", "KMT", "07:15", "07:17", 15, "PF 1"),
            tm.TimetableEntry("Warangal", "WL", "09:42", "09:44", 22, "PF 2"),
        ])
        live_dep = tm.TrainStatus("departed", "Khammam", "khammam", 15, None, None, "", "")
        alerts = engine.process_status(live_dep)
        arr = next(a for a in alerts if a.reason == "station_arrived")
        self.assertEqual(arr.title, "STATION | Khammam (KMT)")
        self.assertIn("Telangana", arr.content)
        self.assertIn("Next: Warangal 09:42 +22m", arr.content)

    def test_delayed_timetable_bundle_parsers(self) -> None:
        _st1, rows1 = tm.parse_confirmtkt_bundle(SAMPLE_CONFIRMTKT_HTML)
        self.assertGreaterEqual(len(rows1), 2)
        self.assertEqual(rows1[0].station, "Gudur Jn")
        self.assertEqual(rows1[0].expected_arr, "01:38")
        self.assertEqual(rows1[0].delay_minutes, 25)

    def test_rate_limits_disabled_allows_fast_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = [1000.0]
            hosts: list[str] = []

            def fake_open(req, timeout=10):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                hosts.append("railyatri" if "railyatri" in url else "confirmtkt")
                return _FakeResponse(SAMPLE_RAILYATRI_HTML if "railyatri" in url else SAMPLE_CONFIRMTKT_HTML)

            cfg = dict(tm.DEFAULT_CONFIG)
            cfg["enable_rate_limits"] = False
            cfg["live_poll_interval_seconds"] = 30
            cfg["live_cache_seconds"] = 0
            client = tm.RateLimitedLiveClient(
                cfg,
                state_path=Path(tmp) / "rate.json",
                clock=lambda: now[0],
                rng=lambda _a, _b: 0.0,
                opener=fake_open,
            )
            _s1, n1 = client.fetch_status()
            now[0] += 30.0
            _s2, n2 = client.fetch_status()
            self.assertEqual(n1, "live_ok:confirmtkt")
            self.assertEqual(n2, "live_ok:railyatri")
            self.assertEqual(hosts, ["confirmtkt", "railyatri"])

    def test_periodic_checkup_timer_and_reset(self) -> None:
        tt = tm.RouteTimetable.from_file(Path(__file__).with_name("routes") / "22646.json")
        assert tt is not None
        now = [0.0]
        cfg = dict(tm.DEFAULT_CONFIG)
        cfg["periodic_checkup_minutes"] = 15
        engine = tm.TrainAlertEngine(cfg, timetable=tt, clock=lambda: now[0])
        engine.update_delayed_timetable([
            tm.TimetableEntry("Khammam", "KMT", "07:59", "08:00", 40, "PF 1"),
            tm.TimetableEntry("Warangal", "WL", "09:39", "09:41", 51, "PF 2"),
        ])
        engine.process_status(tm.TrainStatus("departed", "Khammam", "khammam", 40, None, None, "", ""))
        # First call initializes checkup clock
        self.assertIsNone(engine.maybe_periodic_checkup())
        # 10 min later -> not yet due
        now[0] = 600.0
        self.assertIsNone(engine.maybe_periodic_checkup())
        # Another alert resets the 15-min timer
        engine.mark_alert_sent()
        now[0] = 1200.0
        self.assertIsNone(engine.maybe_periodic_checkup())
        # 15 min after reset -> fires STATUS checkup
        now[0] = 1500.0
        checkup = engine.maybe_periodic_checkup()
        self.assertIsNotNone(checkup)
        assert checkup is not None
        self.assertEqual(checkup.reason, "periodic_checkup")
        self.assertEqual(checkup.title, "STATUS | Khammam")
        self.assertIn("Telangana", checkup.content)
        self.assertIn("Late 40 min", checkup.content)
        self.assertIn("Next: Warangal 09:39 +51m", checkup.content)

    def test_persistent_notification_with_speed(self) -> None:
        tt = tm.RouteTimetable.from_file(Path(__file__).with_name("routes") / "22646.json")
        assert tt is not None
        cfg = dict(tm.DEFAULT_CONFIG)
        engine = tm.TrainAlertEngine(cfg, timetable=tt, clock=lambda: 0.0)
        engine.update_delayed_timetable([
            tm.TimetableEntry("Khammam", "KMT", "07:59", "08:00", 40, "PF 1"),
            tm.TimetableEntry("Warangal", "WL", "09:39", "09:41", 51, "PF 2"),
        ])
        engine.process_status(tm.TrainStatus("departed", "Khammam", "khammam", 40, None, None, "", ""))
        # Two fixes ~1 km apart over 60s -> ~60 km/h
        engine.process_gps(tm.GPSFix(17.2473, 80.1514, 100, "network", 0.0))
        engine.process_gps(tm.GPSFix(17.2563, 80.1514, 100, "network", 60.0))
        p_title, p_content = engine.build_persistent_status()
        self.assertIn("22646", p_title)
        self.assertIn("km/h", p_title)
        self.assertIn("Late 40 min", p_title)
        self.assertIn("Telangana", p_content)
        self.assertIn("Next: Warangal 09:39 +51m", p_content)

    def test_no_ping_pong_between_confirmtkt_and_railyatri(self) -> None:
        tt = tm.RouteTimetable.from_file(Path(__file__).with_name("routes") / "22646.json")
        assert tt is not None
        now = [0.0]
        cfg = dict(tm.DEFAULT_CONFIG)
        cfg["delay_jump_minutes"] = 10
        cfg["delay_cooldown_seconds"] = 900
        engine = tm.TrainAlertEngine(cfg, timetable=tt, clock=lambda: now[0])

        # t=0: ConfirmTkt reports Chinta Kani (Telangana via nearest KMT) + 35m delay
        a1 = engine.process_status(tm.TrainStatus("departed", "Khammam", "khammam", 35, None, None, "", ""))
        self.assertEqual(sorted(a.reason for a in a1), ["delay_increased", "state_entered", "station_arrived"])

        # Rapid 30s alternation: RailYatri lags (Vijayawada/AP, 15m) <-> ConfirmTkt (Khammam/TG, 38m)
        extra_alerts = []
        for i in range(1, 10):
            now[0] = i * 30.0
            if i % 2 == 1:
                s = tm.TrainStatus("departed", "Vijayawada Jn", "vijayawada jn", 15, None, None, "", "")
            else:
                s = tm.TrainStatus("departed", "Khammam", "khammam", 38, None, None, "", "")
            extra_alerts.extend(engine.process_status(s))

        # No repeated DELAY buzzes, no repeated STATE buzzes, no repeated Khammam buzz!
        self.assertEqual([a for a in extra_alerts if a.reason == "delay_increased"], [])
        self.assertEqual([a for a in extra_alerts if a.title == "STATION | Khammam (KMT)"], [])
        self.assertEqual([a for a in extra_alerts if a.title == "STATE | Telangana"], [])

        # After 15-min cooldown + significant >=10m jump (35 -> 48m), DELAY DOES fire
        now[0] = 960.0
        a_big = engine.process_status(tm.TrainStatus("departed", "Khammam", "khammam", 48, None, None, "", ""))
        self.assertEqual([a.reason for a in a_big], ["delay_increased"])

    def test_double_tap_volume_trigger(self) -> None:
        now = [0.0]
        trig = tm.DoubleTapVolumeTrigger(window_seconds=6.0, cooldown_seconds=15.0, clock=lambda: now[0])

        # Initial baseline
        self.assertIsNone(trig.update(3))
        # First Vol+ tap -> arms window
        now[0] = 1.0
        self.assertIsNone(trig.update(4))
        # Decrease ignored
        now[0] = 2.0
        self.assertIsNone(trig.update(3))
        # Second Vol+ tap inside 6s window -> triggers and restores to original base (3)
        now[0] = 3.5
        self.assertEqual(trig.update(4), 3)
        trig.note_restored(3)

        # Within 15s cooldown -> ignored even on double jump
        now[0] = 10.0
        self.assertIsNone(trig.update(5))

        # After cooldown -> fast single-poll jump (+2) triggers immediately
        now[0] = 25.0
        self.assertEqual(trig.update(7), 5)

    def test_parse_railyatri_timetable_and_auto_cache(self) -> None:
        sample_html = """
        <html><body>
        <script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"timeTableData":[{
          "train_number": "12621",
          "train_name": "Tamil Nadu Express",
          "run_days": "MON,TUE,WED,THU,FRI,SAT,SUN",
          "route": [
            {"station_code":"MAS","station_name":"MGR CHENNAI CENTRAL","state_name":"Tamil Nadu","stop":true,"sta_min":0,"std_min":1320,"day":1,"d_day":1,"platform_number":4,"distance_from_source":"0.0","lat":"13.0850613","lng":"80.2751563"},
            {"station_code":"BBQ","station_name":"BASIN BRIDGE JN","state_name":"TAMIL NADU","stop":false,"sta_min":1322,"std_min":1322,"day":1,"d_day":1,"platform_number":0,"distance_from_source":"2.0","lat":"13.102521","lng":"80.271381"},
            {"station_code":"NDLS","station_name":"NEW DELHI","state_name":"DELHI","stop":true,"sta_min":3270,"std_min":0,"day":3,"d_day":3,"platform_number":3,"distance_from_source":"2188.0","lat":"28.642464","lng":"77.220154"}
          ]
        }]}}}
        </script>
        </body></html>
        """
        route = tm.parse_railyatri_timetable(sample_html, "12621")
        self.assertIsNotNone(route)
        assert route is not None
        self.assertEqual(route["train_number"], "12621")
        self.assertEqual(route["source"], "MAS")
        self.assertEqual(route["destination"], "NDLS")
        self.assertEqual(len(route["run_days"]), 7)
        # Non-stopping BBQ filtered out
        self.assertEqual([s["code"] for s in route["stations"]], ["MAS", "NDLS"])
        self.assertIsNone(route["stations"][0]["sch_arr"])
        self.assertEqual(route["stations"][0]["sch_dep"], "22:00")
        self.assertEqual(route["stations"][1]["sch_arr"], "06:30")
        self.assertIsNone(route["stations"][1]["sch_dep"])
        self.assertEqual(route["stations"][1]["state"], "Delhi")

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "12621.json"
            tt = tm.fetch_and_cache_route(
                "12621",
                out_path=out_path,
                opener=lambda _req, timeout=20: _FakeResponse(sample_html),
            )
            self.assertIsNotNone(tt)
            self.assertTrue(out_path.exists())
            assert tt is not None
            self.assertEqual(len(tt.stations), 2)
            self.assertEqual(tt.stations[0].platform, "4")


if __name__ == "__main__":
    unittest.main()
